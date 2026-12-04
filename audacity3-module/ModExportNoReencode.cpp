/**********************************************************************

  Audacity 3 Native Module: mod-export-no-reencode

  Adds "File > Export Without Re-encoding" menu entries that
  inspect live in-memory WaveClips / LabelTracks, automatically detect
  the original imported media file (via UndoManager, RecentFiles, and
  GetInitialImportPath — zero prompts in the common case), and execute
  FFmpeg stream copy (-c copy) without re-encoding.

**********************************************************************/

#include "NoReencodeCore.h"

#include <algorithm>
#include <cmath>
#include <dlfcn.h>
#include <filesystem>
#include <iomanip>
#include <sstream>
#include <string>
#include <vector>

#include <wx/dirdlg.h>
#include <wx/filedlg.h>
#include <wx/filename.h>
#include <wx/string.h>

#include "BasicUI.h"
#include "CommandContext.h"
#include "CommandFlag.h"
#include "CommandManager.h"
#include "Envelope.h"
#include "LabelTrack.h"
#include "MenuRegistry.h"
#include "ModuleConstants.h"
#include "Prefs.h"
#include "Project.h"
#include "RealtimeEffectList.h"
#include "RealtimeEffectState.h"
#include "Tags.h"
#include "Track.h"
#include "UndoManager.h"
#include "WaveClip.h"
#include "WaveTrack.h"

#ifndef AUDACITY_VERSION_STRING
#error "AUDACITY_VERSION_STRING must be defined (e.g. L\"3.7.7\")"
#endif

DEFINE_VERSION_CHECK

namespace fs = std::filesystem;

namespace {

std::string toUtf8(const wxString& s) {
    const auto buf = s.ToUTF8();
    return buf.data() ? std::string(buf.data(), buf.length()) : std::string{};
}

wxString fromUtf8(const std::string& s) {
    return wxString::FromUTF8(s.data(), s.size());
}

TranslatableString verbatim(const std::string& s) {
    return Verbatim(fromUtf8(s));
}

std::vector<std::string> collectActiveEffects(const RealtimeEffectList& list) {
    std::vector<std::string> active;
    if (!list.IsActive()) {
        return active;
    }
    const size_t count = list.GetStatesCount();
    for (size_t i = 0; i < count; ++i) {
        const auto state = list.GetStateAt(i);
        if (state && state->IsEnabled()) {
            active.push_back(toUtf8(state->GetID()));
        }
    }
    return active;
}

no_reencode::ProjectSnapshot captureProjectSnapshot(AudacityProject& project) {
    no_reencode::ProjectSnapshot snap;
    snap.projectName = toUtf8(project.GetProjectName());
    snap.initialImportPath = toUtf8(project.GetInitialImportPath());
    snap.masterActiveEffects = collectActiveEffects(RealtimeEffectList::Get(project));

    // Read UndoManager descriptions (newest first): contains "Imported '/full/path/to/file.mp3'"
    auto& undo = UndoManager::Get(project);
    undo.VisitStates(
        [&](const UndoStackElem& elem) {
            snap.undoDescriptions.push_back(toUtf8(elem.description.Translation()));
        },
        true);

    // Read RecentFiles from gPrefs (highest fileNN = newest)
    if (gPrefs) {
        std::vector<std::string> recentForward;
        int misses = 0;
        for (int idx = 1; idx <= 24; ++idx) {
            wxString val;
            const wxString key = wxString::Format(wxT("/RecentFiles/file%02d"), idx);
            if (gPrefs->Read(key, &val) && !val.empty()) {
                recentForward.push_back(toUtf8(val));
                misses = 0;
            } else if (++misses >= 2) {
                break;
            }
        }
        for (auto it = recentForward.rbegin(); it != recentForward.rend(); ++it) {
            snap.recentFiles.push_back(*it);
        }

        const char* dirKeys[] = {
            "/Directories/Import/LastUsed",
            "/Directories/Open/LastUsed",
            "/Directories/Import/Default",
            "/Directories/Open/Default",
        };
        for (const char* key : dirKeys) {
            wxString val;
            if (gPrefs->Read(wxString::FromUTF8(key), &val) && !val.empty()) {
                snap.searchDirs.push_back(toUtf8(val));
            }
        }
    }

    // Read metadata tags
    const auto& tags = Tags::Get(project);
    for (const auto& [name, value] : tags.GetRange()) {
        snap.tags.emplace_back(toUtf8(name), toUtf8(value));
    }

    // Read WaveTracks and LabelTracks
    auto& tracks = TrackList::Get(project);
    int waveIdx = 0;
    int labelIdx = 0;
    for (auto* track : tracks) {
        track->TypeSwitch(
            [&](WaveTrack& wt) {
                no_reencode::TrackData td;
                td.index = waveIdx++;
                td.name = toUtf8(wt.GetName());
                td.rate = wt.GetRate();
                td.channels = static_cast<int>(wt.NChannels());
                td.mute = wt.GetMute();
                td.solo = wt.GetSolo();
                td.gain = static_cast<double>(wt.GetVolume());
                td.pan = static_cast<double>(wt.GetPan());
                td.activeEffects = collectActiveEffects(RealtimeEffectList::Get(wt));

                for (const auto& clip : wt.Intervals()) {
                    if (!clip) {
                        continue;
                    }
                    no_reencode::ClipData cd;
                    cd.name = toUtf8(clip->GetName());
                    cd.offset = clip->GetSequenceStartTime();
                    cd.trimLeft = clip->GetTrimLeft();
                    cd.trimRight = clip->GetTrimRight();
                    cd.numSamples = clip->GetSequenceSamplesCount().as_long_long();
                    cd.sampleRate = static_cast<double>(clip->GetRate());
                    cd.centShift = clip->GetCentShift();
                    cd.stretchRatio = clip->GetStretchRatio();

                    const auto& env = clip->GetEnvelope();
                    cd.envelopeDefault = env.GetDefaultValue();
                    if (std::abs(cd.envelopeDefault - 1.0) > 1e-6) {
                        cd.hasNonUnityEnvelope = true;
                    }
                    const size_t nPts = env.GetNumberOfPoints();
                    cd.envelopePoints.reserve(nPts);
                    for (size_t k = 0; k < nPts; ++k) {
                        const double ptT = env[static_cast<int>(k)].GetT();
                        const double ptVal = env[static_cast<int>(k)].GetVal();
                        cd.envelopePoints.emplace_back(ptT, ptVal);
                        if (std::abs(ptVal - 1.0) > 1e-6) {
                            cd.hasNonUnityEnvelope = true;
                        }
                    }
                    std::sort(
                        cd.envelopePoints.begin(),
                        cd.envelopePoints.end(),
                        [](const auto& a, const auto& b) { return a.first < b.first; });
                    td.clips.push_back(std::move(cd));
                }
                snap.waveTracks.push_back(std::move(td));
            },
            [&](LabelTrack& lt) {
                no_reencode::LabelTrackData ltd;
                ltd.index = labelIdx++;
                ltd.name = toUtf8(lt.GetName());
                for (const auto& lbl : lt.GetLabels()) {
                    double t0 = lbl.getT0();
                    double t1 = lbl.getT1();
                    if (t1 < t0) {
                        std::swap(t0, t1);
                    }
                    ltd.labels.push_back({t0, t1, toUtf8(lbl.title)});
                }
                snap.labelTracks.push_back(std::move(ltd));
            });
    }

    return snap;
}

void showInfo(const std::string& title, const std::string& message, BasicUI::Icon icon) {
    BasicUI::ShowMessageBox(
        verbatim(message),
        BasicUI::MessageBoxOptions{}
            .Caption(verbatim(title))
            .IconStyle(icon)
            .ButtonStyle(BasicUI::Button::Ok));
}

bool confirmWarnings(const std::string& title, const no_reencode::ExportPlan& plan) {
    std::ostringstream oss;
    oss << "Stream copy (-c copy) warnings:\n\n";
    for (const auto& w : plan.warnings) {
        oss << "- " << w << "\n";
    }
    if (plan.hasDestructiveEditWarning && !plan.segments.empty()) {
        oss << "\nPlanned source range(s) that would be copied:\n";
        constexpr size_t kMaxPreview = 8;
        const size_t shown = std::min(plan.segments.size(), kMaxPreview);
        for (size_t i = 0; i < shown; ++i) {
            const auto& seg = plan.segments[i];
            if (seg.isSilence) {
                oss << "  " << (i + 1) << ". [silence] ("
                    << no_reencode::formatTime(seg.duration()) << ")\n";
            } else {
                oss << "  " << (i + 1) << ". ["
                    << no_reencode::formatTime(seg.start) << " .. "
                    << no_reencode::formatTime(seg.end) << "] ("
                    << no_reencode::formatTime(seg.duration()) << ")\n";
            }
        }
        if (plan.segments.size() > kMaxPreview) {
            oss << "  ... (+" << (plan.segments.size() - kMaxPreview) << " more)\n";
        }
    }
    oss << "\nContinue export without re-encoding anyway?";

    auto options = BasicUI::MessageBoxOptions{}
                       .Caption(verbatim(title))
                       .IconStyle(BasicUI::Icon::Warning)
                       .ButtonStyle(BasicUI::Button::YesNo);
    if (plan.hasDestructiveEditWarning) {
        options = std::move(options).DefaultIsNo();
    }
    const auto res = BasicUI::ShowMessageBox(verbatim(oss.str()), std::move(options));
    return res == BasicUI::MessageBoxResult::Yes;
}

std::vector<std::pair<std::string, std::string>> readProjectTags(const AudacityProject& project) {
    std::vector<std::pair<std::string, std::string>> result;
    const auto& tags = Tags::Get(project);
    for (const auto& [name, value] : tags.GetRange()) {
        result.emplace_back(toUtf8(name), toUtf8(value));
    }
    return result;
}

bool showMetadataTagsDialog(const CommandContext& context) {
    using EditProjectMetadataFn = bool (*)(
        AudacityProject&, const TranslatableString&, const TranslatableString&);
    void* sym = ::dlsym(
        RTLD_DEFAULT,
        "_ZN16TagsEditorDialog19EditProjectMetadataER15AudacityProjectRK18TranslatableStringS4_");
    if (sym != nullptr) {
        auto fn = reinterpret_cast<EditProjectMetadataFn>(sym);
        return fn(context.project, XO("Edit Metadata Tags"), XO("Exported Tags"));
    }
    CommandManager::Get(context.project)
        .HandleTextualCommand(wxT("EditMetaData"), context, AlwaysEnabledFlag, true);
    return true;
}

void runExportNoReencode(
    const CommandContext& context,
    no_reencode::ExportMode mode,
    bool invert,
    bool split,
    bool includeChapters = false) {
    auto& project = context.project;
    const std::string kTitle = "Export Without Re-encoding (FFmpeg -c copy)";
    const auto snap = captureProjectSnapshot(project);

    // 1. Auto-detect original media file (zero prompt in the common case)
    std::string mediaPath;
    std::string detectedReason;
    if (const auto found = no_reencode::discoverMediaFile(snap)) {
        mediaPath = found->path;
        detectedReason = found->reason;
    } else {
        wxString startDir;
        if (!snap.initialImportPath.empty()) {
            startDir = fromUtf8(snap.initialImportPath);
        } else if (!snap.searchDirs.empty()) {
            startDir = fromUtf8(snap.searchDirs[0]);
        }
        wxFileDialog openDlg(
            nullptr,
            wxT("Select original compressed media file for export without re-encoding"),
            startDir,
            wxEmptyString,
            wxT("Media files|*.mp3;*.m4a;*.aac;*.opus;*.ogg;*.flac;*.wav;*.mp4;*.mkv;*.webm;*.mp2;*.wma;*.ac3;*.mka|All files|*.*"),
            wxFD_OPEN | wxFD_FILE_MUST_EXIST);
        if (openDlg.ShowModal() != wxID_OK) {
            return;
        }
        mediaPath = toUtf8(openDlg.GetPath());
        detectedReason = "selected manually";
    }

    // 2. Probe source media via ffprobe
    const auto probe = no_reencode::probeMedia(mediaPath);
    if (!probe.ok()) {
        showInfo(kTitle, probe.error, BasicUI::Icon::Error);
        return;
    }

    // 3. Build & validate export plan (preserve timeline gaps as silence in single-file audio export,
    // except Ogg Vorbis where generated silence cannot reliably concat with copied Vorbis codebooks)
    const bool isVorbis = (probe.audioCodec == "vorbis");
    const bool preserveGaps = !split && !probe.hasRealVideo && !isVorbis;
    auto plan = no_reencode::buildExportPlan(
        snap,
        probe.duration,
        mode,
        invert,
        preserveGaps,
        probe.audioCodec,
        includeChapters && !split);
    if (!plan.ok()) {
        showInfo(kTitle, plan.error, BasicUI::Icon::Error);
        return;
    }
    const double gainDb =
        (std::abs(plan.trackGain - 1.0) > 1e-4) ? no_reencode::linearGainToDb(plan.trackGain) : 0.0;
    if (isVorbis && plan.collapsedGaps) {
        plan.warnings.push_back(
            "Ogg Vorbis clips cannot reliably concatenate with generated silence due to "
            "encoder-specific codebook headers; timeline gaps will be collapsed "
            "(clips joined back-to-back).");
    }
    if (probe.hasAttachedPic) {
        plan.warnings.push_back(
            "Input contains embedded cover art (attached_pic); mapping audio only (-map 0:a) "
            "for reliable stream-copy muxing.");
    }
    if (!plan.warnings.empty() && !confirmWarnings(kTitle, plan)) {
        return;
    }

    const fs::path srcPath(mediaPath);
    const std::string ext = srcPath.extension().string();
    const std::string stem = srcPath.stem().string();
    const std::string parentDir = srcPath.parent_path().string();

    // 4. Ask for output destination, show Audacity's "Edit Metadata Tags", then execute ffmpeg -c copy
    if (split) {
        wxDirDialog dirDlg(
            nullptr,
            wxT("Select output folder for split files (no re-encoding)"),
            fromUtf8(parentDir),
            wxDD_DEFAULT_STYLE);
        if (dirDlg.ShowModal() != wxID_OK) {
            return;
        }
        const std::string outDir = toUtf8(dirDlg.GetPath());
        if (!showMetadataTagsDialog(context)) {
            return;
        }
        const auto updatedTags = readProjectTags(project);
        const auto [written, err] = no_reencode::exportSplit(
            probe, plan.segments, outDir, updatedTags, true, "ffmpeg", true, gainDb);
        if (!err.empty()) {
            showInfo(kTitle, err, BasicUI::Icon::Error);
            return;
        }
        std::ostringstream msg;
        msg << "Exported " << written.size() << " file(s) without re-encoding.\n\n"
            << "Source: " << mediaPath << " (" << detectedReason << ")\n"
            << "Codec: " << probe.audioCodec << "\n"
            << "Folder: " << outDir;
        showInfo(kTitle, msg.str(), BasicUI::Icon::Information);
        return;
    }

    const std::string defaultName = stem + "_no_reencode" + ext;
    const std::string wildcard =
        ext.size() > 1 ? ("Same format (*" + ext + ")|*" + ext + "|All files|*.*") : "All files|*.*";
    wxFileDialog saveDlg(
        nullptr,
        wxT("Export Audio Without Re-encoding"),
        fromUtf8(parentDir),
        fromUtf8(defaultName),
        fromUtf8(wildcard),
        wxFD_SAVE | wxFD_OVERWRITE_PROMPT);
    if (saveDlg.ShowModal() != wxID_OK) {
        return;
    }
    const std::string outFile = toUtf8(saveDlg.GetPath());

    if (!showMetadataTagsDialog(context)) {
        return;
    }
    const auto updatedTags = readProjectTags(project);

    const std::string err = no_reencode::exportConcat(
        probe, plan.segments, outFile, updatedTags, true, "ffmpeg", true, plan.chapters, gainDb);
    if (!err.empty()) {
        showInfo(kTitle, err, BasicUI::Icon::Error);
        return;
    }

    size_t clipSegs = 0;
    size_t silenceSegs = 0;
    for (const auto& s : plan.segments) {
        if (s.isSilence) {
            ++silenceSegs;
        } else {
            ++clipSegs;
        }
    }
    std::ostringstream msg;
    msg << "Exported without re-encoding!\n\n"
        << "Source: " << mediaPath << " (" << detectedReason << ")\n"
        << "Output: " << outFile << "\n"
        << "Codec: " << probe.audioCodec << "\n"
        << "Segments: " << clipSegs << " copied";
    if (silenceSegs > 0) {
        msg << ", " << silenceSegs << " silence gap(s)";
    }
    msg << " (" << plan.sourceDescription << ")\n"
        << "Duration: ~" << no_reencode::formatTime(plan.totalDuration());
    if (!plan.chapters.empty()) {
        msg << "\nChapters: " << plan.chapters.size() << " embedded";
    }
    if (std::abs(gainDb) > 0.01 || plan.hasEnvelopeGain) {
        msg << "\nLossless gain: " << std::fixed << std::setprecision(2)
            << (gainDb >= 0.0 ? "+" : "") << gainDb << " dB";
        if (plan.hasEnvelopeGain) {
            msg << " + clip envelope";
        }
        if (probe.audioCodec == "opus") {
            msg << " (OpusHead output_gain)";
        } else if (probe.audioCodec == "mp3") {
            msg << " (MP3 global_gain, 1.5 dB steps)";
        } else {
            msg << " (REPLAYGAIN_TRACK_GAIN tag)";
        }
    }
    showInfo(kTitle, msg.str(), BasicUI::Icon::Information);
}

void OnExportNoReencodeAuto(const CommandContext& context) {
    runExportNoReencode(context, no_reencode::ExportMode::Auto, false, false, false);
}

void OnExportNoReencodeRemoveLabels(const CommandContext& context) {
    runExportNoReencode(context, no_reencode::ExportMode::Labels, true, false, false);
}

void OnExportNoReencodeSplit(const CommandContext& context) {
    runExportNoReencode(context, no_reencode::ExportMode::Auto, false, true, false);
}

void OnExportNoReencodeChapters(const CommandContext& context) {
    runExportNoReencode(context, no_reencode::ExportMode::Clips, false, false, true);
}

void RegisterMenuItems() {
    using namespace MenuRegistry;
    static AttachedItem sAttachment{
        Menu(
            wxT("ExportNoReencode"),
            XXO("Export &Without Re-encoding"),
            Command(
                wxT("ExportNoReencodeAuto"),
                XXO("Export &Without Re-encoding (FFmpeg -c copy)..."),
                OnExportNoReencodeAuto,
                AlwaysEnabledFlag),
            Command(
                wxT("ExportNoReencodeRemoveLabels"),
                XXO("Export Without Re-encoding — &Remove Labeled Regions..."),
                OnExportNoReencodeRemoveLabels,
                AlwaysEnabledFlag),
            Command(
                wxT("ExportNoReencodeSplit"),
                XXO("Export Without Re-encoding — &Split to Files..."),
                OnExportNoReencodeSplit,
                AlwaysEnabledFlag),
            Command(
                wxT("ExportNoReencodeChapters"),
                XXO("Export Without Re-encoding — Embed Labels as &Chapters..."),
                OnExportNoReencodeChapters,
                AlwaysEnabledFlag)),
        Placement{wxT("File/Import-Export"), {OrderingHint::After, wxT("Export")}}};
}

} // namespace

extern "C" {

DLL_API int ModuleDispatch(ModuleDispatchTypes type) {
    if (type == ModuleInitialize) {
        RegisterMenuItems();
    }
    return 1;
}

} // extern "C"
