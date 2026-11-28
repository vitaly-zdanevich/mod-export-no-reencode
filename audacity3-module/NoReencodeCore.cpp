#include "NoReencodeCore.h"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <set>
#include <sstream>
#include <unordered_map>

#include <poll.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

namespace fs = std::filesystem;

namespace no_reencode {
namespace {

constexpr double kMinSegmentSec = 1e-3;
constexpr double kDurationMismatchToleranceSec = 0.25;
constexpr double kDiscoveryDurationToleranceSec = 0.5;
constexpr double kEndEpsilonSec = 1e-4;

std::string toLower(std::string s) {
    for (char& ch : s) {
        ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
    }
    return s;
}

std::string toUpper(std::string s) {
    for (char& ch : s) {
        ch = static_cast<char>(std::toupper(static_cast<unsigned char>(ch)));
    }
    return s;
}

std::string trim(const std::string& s) {
    size_t start = 0;
    while (start < s.size() && std::isspace(static_cast<unsigned char>(s[start]))) {
        ++start;
    }
    size_t end = s.size();
    while (end > start && std::isspace(static_cast<unsigned char>(s[end - 1]))) {
        --end;
    }
    return s.substr(start, end - start);
}

bool isMediaExtension(const std::string& extLower) {
    static const std::set<std::string> kMediaExts = {
        ".mp3", ".m4a", ".aac", ".opus", ".ogg", ".oga", ".flac",
        ".wav", ".wave", ".aif", ".aiff", ".mp2", ".wma", ".ac3",
        ".wv", ".mka", ".mp4", ".m4v", ".mkv", ".mov", ".webm",
        ".avi", ".ts",
    };
    return kMediaExts.count(extLower) > 0;
}

bool isExistingMediaFile(const fs::path& p) {
    std::error_code ec;
    if (!fs::is_regular_file(p, ec)) {
        return false;
    }
    return isMediaExtension(toLower(p.extension().string()));
}

std::string stripTrailingStreamNumber(const std::string& name) {
    // Audacity appends " 1", " 2" when importing multi-stream containers
    size_t end = name.size();
    while (end > 0 && std::isdigit(static_cast<unsigned char>(name[end - 1]))) {
        --end;
    }
    if (end < name.size() && end > 0 && name[end - 1] == ' ') {
        return trim(name.substr(0, end));
    }
    return {};
}

std::string formatSecondsFixed(double seconds) {
    std::ostringstream oss;
    oss << std::fixed << std::setprecision(6) << (seconds > 0.0 ? seconds : 0.0);
    return oss.str();
}

std::string escapeConcatPath(const fs::path& p) {
    std::error_code ec;
    const std::string raw = fs::weakly_canonical(p, ec).string();
    const std::string& src = ec ? p.string() : raw;
    std::string out;
    out.reserve(src.size() + 8);
    for (char c : src) {
        if (c == '\'') {
            out += "'\\''";
        } else {
            out += c;
        }
    }
    return out;
}

std::vector<std::pair<std::string, std::string>> mapProjectTags(
    const std::vector<std::pair<std::string, std::string>>& tags) {
    static const std::unordered_map<std::string, std::string> kMap = {
        {"TITLE", "title"},
        {"ARTIST", "artist"},
        {"ALBUM", "album"},
        {"TRACKNUMBER", "track"},
        {"YEAR", "date"},
        {"GENRE", "genre"},
        {"COMMENTS", "comment"},
        {"COPYRIGHT", "copyright"},
    };
    std::vector<std::pair<std::string, std::string>> mapped;
    for (const auto& [k, v] : tags) {
        if (v.empty()) {
            continue;
        }
        const auto it = kMap.find(toUpper(k));
        mapped.emplace_back(it != kMap.end() ? it->second : k, v);
    }
    return mapped;
}

void appendStreamMapArgs(const MediaProbe& probe, std::vector<std::string>& args) {
    if (probe.hasRealVideo) {
        args.push_back("-map");
        args.push_back("0:v");
        args.push_back("-map");
        args.push_back("0:a");
    } else {
        args.push_back("-map");
        args.push_back("0:a");
    }
}

std::vector<const TrackData*> audibleWaveTracks(const ProjectSnapshot& snap) {
    bool anySolo = false;
    for (const auto& t : snap.waveTracks) {
        if (t.solo) {
            anySolo = true;
            break;
        }
    }
    std::vector<const TrackData*> result;
    for (const auto& t : snap.waveTracks) {
        const bool audible = anySolo ? t.solo : !t.mute;
        if (audible && !t.clips.empty()) {
            result.push_back(&t);
        }
    }
    return result;
}

bool hasClipEdits(const TrackData& track) {
    if (track.clips.size() != 1) {
        return true;
    }
    const auto& c = track.clips[0];
    return c.trimLeft > 1e-4 || c.trimRight > 1e-4;
}

std::vector<Segment> invertSegments(const std::vector<Segment>& segments, double mediaDuration) {
    std::vector<std::pair<double, double>> clamped;
    for (const auto& seg : segments) {
        const double s = std::clamp(seg.start, 0.0, mediaDuration);
        const double e = std::clamp(seg.end, 0.0, mediaDuration);
        if (e - s > kMinSegmentSec) {
            clamped.emplace_back(s, e);
        }
    }
    if (clamped.empty()) {
        return {{0.0, mediaDuration, ""}};
    }
    std::sort(clamped.begin(), clamped.end());
    std::vector<std::pair<double, double>> merged;
    merged.push_back(clamped[0]);
    for (size_t i = 1; i < clamped.size(); ++i) {
        if (clamped[i].first <= merged.back().second + kMinSegmentSec) {
            merged.back().second = std::max(merged.back().second, clamped[i].second);
        } else {
            merged.push_back(clamped[i]);
        }
    }
    std::vector<Segment> kept;
    double cursor = 0.0;
    for (const auto& [s, e] : merged) {
        if (s - cursor > kMinSegmentSec) {
            kept.push_back({cursor, s, ""});
        }
        cursor = std::max(cursor, e);
    }
    if (mediaDuration - cursor > kMinSegmentSec) {
        kept.push_back({cursor, mediaDuration, ""});
    }
    return kept;
}

std::vector<std::string> buildExtractArgs(
    const std::string& ffmpegBin,
    const MediaProbe& probe,
    const Segment& seg,
    const std::string& outputPath,
    const std::vector<std::pair<std::string, std::string>>& extraMetadata) {
    std::vector<std::string> args = {
        ffmpegBin, "-hide_banner", "-loglevel", "warning", "-y",
    };
    if (seg.start > kEndEpsilonSec) {
        args.push_back("-ss");
        args.push_back(formatSecondsFixed(seg.start));
    }
    if (!probe.duration.has_value() || seg.end < (*probe.duration - kEndEpsilonSec)) {
        args.push_back("-to");
        args.push_back(formatSecondsFixed(seg.end));
    }
    args.push_back("-i");
    args.push_back(probe.path);
    appendStreamMapArgs(probe, args);
    args.push_back("-map_metadata");
    args.push_back("0");
    for (const auto& [k, v] : extraMetadata) {
        args.push_back("-metadata");
        args.push_back(k + "=" + v);
    }
    args.push_back("-c");
    args.push_back("copy");
    args.push_back("-avoid_negative_ts");
    args.push_back("make_zero");
    args.push_back(outputPath);
    return args;
}

} // namespace

ExecResult runProcess(const std::vector<std::string>& args) {
    ExecResult result;
    if (args.empty()) {
        result.stderrText = "Empty command";
        return result;
    }

    int outPipe[2] = {-1, -1};
    int errPipe[2] = {-1, -1};
    if (::pipe(outPipe) != 0) {
        result.stderrText = "Failed to create stdout pipe";
        return result;
    }
    if (::pipe(errPipe) != 0) {
        ::close(outPipe[0]);
        ::close(outPipe[1]);
        result.stderrText = "Failed to create stderr pipe";
        return result;
    }

    const pid_t pid = ::fork();
    if (pid < 0) {
        ::close(outPipe[0]);
        ::close(outPipe[1]);
        ::close(errPipe[0]);
        ::close(errPipe[1]);
        result.stderrText = "fork() failed";
        return result;
    }

    if (pid == 0) {
        ::dup2(outPipe[1], STDOUT_FILENO);
        ::dup2(errPipe[1], STDERR_FILENO);
        ::close(outPipe[0]);
        ::close(outPipe[1]);
        ::close(errPipe[0]);
        ::close(errPipe[1]);

        std::vector<char*> argv;
        argv.reserve(args.size() + 1);
        for (const auto& a : args) {
            argv.push_back(const_cast<char*>(a.c_str()));
        }
        argv.push_back(nullptr);
        ::execvp(argv[0], argv.data());
        std::fprintf(stderr, "execvp(%s) failed: %s\n", argv[0], std::strerror(errno));
        ::_exit(127);
    }

    ::close(outPipe[1]);
    ::close(errPipe[1]);

    // Drain stdout and stderr concurrently with poll() so neither pipe can deadlock.
    struct pollfd fds[2];
    fds[0].fd = outPipe[0];
    fds[0].events = POLLIN;
    fds[1].fd = errPipe[0];
    fds[1].events = POLLIN;
    int openCount = 2;
    char buf[4096];

    while (openCount > 0) {
        const int rc = ::poll(fds, 2, -1);
        if (rc < 0) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        for (int i = 0; i < 2; ++i) {
            if (fds[i].fd < 0) {
                continue;
            }
            if (fds[i].revents & (POLLIN | POLLHUP | POLLERR)) {
                const ssize_t n = ::read(fds[i].fd, buf, sizeof(buf));
                if (n > 0) {
                    (i == 0 ? result.stdoutText : result.stderrText)
                        .append(buf, static_cast<size_t>(n));
                } else {
                    ::close(fds[i].fd);
                    fds[i].fd = -1;
                    --openCount;
                }
            }
        }
    }
    if (fds[0].fd >= 0) {
        ::close(fds[0].fd);
    }
    if (fds[1].fd >= 0) {
        ::close(fds[1].fd);
    }

    int status = 0;
    if (::waitpid(pid, &status, 0) > 0) {
        if (WIFEXITED(status)) {
            result.exitCode = WEXITSTATUS(status);
        } else {
            result.exitCode = -1;
        }
    }
    return result;
}

std::vector<std::string> extractImportedPathsFromUndo(
    const std::vector<std::string>& descriptions) {
    // Audacity pushes "Imported '/full/path/to/file.ext'" (or localized equivalent containing '...')
    std::vector<std::string> paths;
    std::set<std::string> seen;
    for (const auto& desc : descriptions) {
        const size_t firstQuote = desc.find('\'');
        if (firstQuote == std::string::npos) {
            continue;
        }
        const size_t lastQuote = desc.rfind('\'');
        if (lastQuote <= firstQuote + 1) {
            continue;
        }
        const std::string candidate = desc.substr(firstQuote + 1, lastQuote - firstQuote - 1);
        if (candidate.empty()) {
            continue;
        }
        const fs::path p(candidate);
        if (isExistingMediaFile(p)) {
            std::error_code ec;
            const std::string canon = fs::weakly_canonical(p, ec).string();
            const std::string key = ec ? p.string() : canon;
            if (seen.insert(key).second) {
                paths.push_back(key);
            }
        }
    }
    return paths;
}

MediaProbe probeMedia(const std::string& mediaPath, const std::string& ffprobeBin) {
    MediaProbe probe;
    probe.path = mediaPath;

    if (!fs::is_regular_file(mediaPath)) {
        probe.error = "Media file not found: " + mediaPath;
        return probe;
    }

    const auto res = runProcess({
        ffprobeBin,
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,codec_name:stream_disposition=attached_pic",
        "-of",
        "default=noprint_wrappers=1",
        mediaPath,
    });
    if (res.exitCode != 0) {
        probe.error = "ffprobe failed: " + trim(res.stderrText);
        return probe;
    }

    // Parse key=value stream blocks from ffprobe default output
    std::istringstream iss(res.stdoutText);
    std::string line;
    std::string currentCodecType;
    std::string currentCodecName;
    bool currentAttachedPic = false;

    auto flushStream = [&]() {
        if (currentCodecType == "audio") {
            probe.hasAudio = true;
            if (probe.audioCodec.empty()) {
                probe.audioCodec = currentCodecName;
            }
        } else if (currentCodecType == "video") {
            if (currentAttachedPic) {
                probe.hasAttachedPic = true;
            } else {
                probe.hasRealVideo = true;
            }
        }
        currentCodecType.clear();
        currentCodecName.clear();
        currentAttachedPic = false;
    };

    while (std::getline(iss, line)) {
        line = trim(line);
        const size_t eq = line.find('=');
        if (eq == std::string::npos) {
            continue;
        }
        const std::string key = line.substr(0, eq);
        const std::string val = line.substr(eq + 1);
        if (key == "codec_name") {
            if (!currentCodecType.empty() || !currentCodecName.empty()) {
                flushStream();
            }
            currentCodecName = val;
        } else if (key == "codec_type") {
            if (!currentCodecType.empty()) {
                flushStream();
            }
            currentCodecType = val;
        } else if (key == "DISPOSITION:attached_pic") {
            currentAttachedPic = (val == "1");
        } else if (key == "duration" && val != "N/A" && !val.empty()) {
            try {
                probe.duration = std::stod(val);
            } catch (...) {
            }
        }
    }
    flushStream();

    if (!probe.hasAudio) {
        probe.error = "No audio streams found in " + mediaPath;
    }
    return probe;
}

std::optional<DiscoveryResult> discoverMediaFile(
    const ProjectSnapshot& snapshot,
    const std::string& ffprobeBin) {
    // Expected stems from audible tracks & clips
    std::set<std::string> stemLowers;
    auto addStem = [&](const std::string& raw) {
        const std::string cleaned = trim(raw);
        if (cleaned.empty()) {
            return;
        }
        stemLowers.insert(toLower(cleaned));
        stemLowers.insert(toLower(fs::path(cleaned).stem().string()));
        const std::string stripped = stripTrailingStreamNumber(cleaned);
        if (!stripped.empty()) {
            stemLowers.insert(toLower(stripped));
        }
    };
    for (const auto& track : snapshot.waveTracks) {
        addStem(track.name);
        for (const auto& clip : track.clips) {
            addStem(clip.name);
        }
    }
    if (!snapshot.projectName.empty()) {
        addStem(snapshot.projectName);
    }

    std::optional<double> expectedDuration;
    for (const auto& track : snapshot.waveTracks) {
        for (const auto& clip : track.clips) {
            const double d = clip.sequenceDuration();
            if (d > 0.0 && (!expectedDuration.has_value() || d > *expectedDuration)) {
                expectedDuration = d;
            }
        }
    }

    auto matchesDuration = [&](const std::string& path) -> bool {
        if (!expectedDuration.has_value()) {
            return false;
        }
        const auto p = probeMedia(path, ffprobeBin);
        return p.ok() && p.duration.has_value() &&
               std::abs(*p.duration - *expectedDuration) <= kDiscoveryDurationToleranceSec;
    };

    // 1. Exact paths recorded in Audacity's in-memory UndoManager ("Imported '<path>'")
    const auto undoPaths = extractImportedPathsFromUndo(snapshot.undoDescriptions);
    if (undoPaths.size() == 1) {
        return DiscoveryResult{undoPaths[0], "from Audacity undo history"};
    }
    for (const auto& p : undoPaths) {
        if (matchesDuration(p)) {
            return DiscoveryResult{p, "from Audacity undo history (duration match)"};
        }
    }
    if (!undoPaths.empty()) {
        return DiscoveryResult{undoPaths[0], "from Audacity undo history"};
    }

    // 2. Collect stem-matching candidates from RecentFiles + searchDirs
    std::vector<std::pair<std::string, std::string>> stemCandidates;
    std::set<std::string> seenCandidates;
    auto addCandidate = [&](const fs::path& p, const std::string& reason) {
        if (!isExistingMediaFile(p)) {
            return;
        }
        std::error_code ec;
        const std::string canon = fs::weakly_canonical(p, ec).string();
        const std::string key = ec ? p.string() : canon;
        if (seenCandidates.insert(key).second) {
            stemCandidates.emplace_back(key, reason);
        }
    };

    std::vector<std::string> validRecent;
    for (const auto& r : snapshot.recentFiles) {
        const fs::path p(r);
        if (isExistingMediaFile(p)) {
            validRecent.push_back(r);
            if (stemLowers.count(toLower(p.stem().string())) > 0) {
                addCandidate(p, "from Audacity RecentFiles");
            }
        }
    }

    std::vector<std::string> allDirs;
    if (!snapshot.initialImportPath.empty()) {
        allDirs.push_back(snapshot.initialImportPath);
    }
    for (const auto& d : snapshot.searchDirs) {
        allDirs.push_back(d);
    }

    for (const auto& dirStr : allDirs) {
        std::error_code ec;
        const fs::path dir(dirStr);
        if (!fs::is_directory(dir, ec)) {
            continue;
        }
        for (const auto& entry : fs::directory_iterator(dir, ec)) {
            if (ec) {
                break;
            }
            const fs::path ep = entry.path();
            if (isExistingMediaFile(ep) && stemLowers.count(toLower(ep.stem().string())) > 0) {
                addCandidate(ep, "from directory " + dir.string());
            }
        }
    }

    if (expectedDuration.has_value()) {
        for (const auto& [path, reason] : stemCandidates) {
            if (matchesDuration(path)) {
                return DiscoveryResult{path, reason + " (stem + duration match)"};
            }
        }
    }
    if (!stemCandidates.empty()) {
        return DiscoveryResult{stemCandidates[0].first, stemCandidates[0].second + " (stem match)"};
    }

    // 3. Track was renamed: fallback to unique duration match in RecentFiles
    if (expectedDuration.has_value()) {
        std::vector<std::string> durMatches;
        for (const auto& r : validRecent) {
            if (matchesDuration(r)) {
                durMatches.push_back(r);
            }
        }
        if (durMatches.size() == 1) {
            return DiscoveryResult{durMatches[0], "from Audacity RecentFiles (duration match)"};
        }
    }

    return std::nullopt;
}

ExportPlan buildExportPlan(
    const ProjectSnapshot& snapshot,
    std::optional<double> mediaDuration,
    ExportMode mode,
    bool invert) {
    ExportPlan plan;

    const auto audibleWaves = audibleWaveTracks(snapshot);
    const LabelTrackData* firstLabels = nullptr;
    int nonEmptyLabelTracks = 0;
    for (const auto& lt : snapshot.labelTracks) {
        if (!lt.labels.empty()) {
            if (firstLabels == nullptr) {
                firstLabels = &lt;
            }
            ++nonEmptyLabelTracks;
        }
    }

    ExportMode resolved = mode;
    if (resolved == ExportMode::Auto) {
        if (firstLabels != nullptr && (audibleWaves.empty() || !hasClipEdits(*audibleWaves[0]))) {
            resolved = ExportMode::Labels;
        } else if (!audibleWaves.empty()) {
            resolved = ExportMode::Clips;
            if (firstLabels != nullptr) {
                plan.warnings.push_back(
                    "Project has both edited clips and labels; exporting clips. "
                    "Use the label-specific menu item if you want to cut by labels.");
            }
        } else if (firstLabels != nullptr) {
            resolved = ExportMode::Labels;
        } else {
            plan.error = "Project contains neither audible audio clips nor labels.";
            return plan;
        }
    }
    plan.resolvedMode = resolved;

    if (resolved == ExportMode::Clips) {
        if (audibleWaves.empty()) {
            plan.error = "No audible wave tracks with clips found in the project.";
            return plan;
        }
        if (audibleWaves.size() > 1) {
            plan.warnings.push_back(
                "Multiple audible wave tracks found; FFmpeg stream copy cannot mix tracks. "
                "Using the first audible track ('" + audibleWaves[0]->name + "').");
        }
        const TrackData& track = *audibleWaves[0];
        plan.sourceDescription = "wave track '" + track.name + "' (" +
                                 std::to_string(track.clips.size()) + " clip(s))";

        if (!snapshot.masterActiveEffects.empty()) {
            plan.warnings.push_back(
                "Active master realtime effects will be ignored during stream copy.");
        }
        if (!track.activeEffects.empty()) {
            plan.warnings.push_back(
                "Active track realtime effects will be ignored during stream copy.");
        }
        if (std::abs(track.gain - 1.0) > 1e-4) {
            plan.warnings.push_back(
                "Track gain is not 1.0; volume changes are ignored during stream copy.");
        }
        if (std::abs(track.pan) > 1e-4) {
            plan.warnings.push_back(
                "Track pan is not 0.0; pan changes are ignored during stream copy.");
        }

        auto sortedClips = track.clips;
        std::sort(sortedClips.begin(), sortedClips.end(), [](const ClipData& a, const ClipData& b) {
            if (a.playStart() != b.playStart()) {
                return a.playStart() < b.playStart();
            }
            return a.playEnd() < b.playEnd();
        });

        for (size_t i = 0; i < sortedClips.size(); ++i) {
            const auto& clip = sortedClips[i];
            if (clip.centShift != 0 || std::abs(clip.stretchRatio - 1.0) > 1e-4) {
                plan.warnings.push_back(
                    "Clip '" + clip.name + "' has pitch/speed changes; ignored during stream copy.");
            }
            if (clip.hasNonUnityEnvelope) {
                plan.warnings.push_back(
                    "Clip '" + clip.name + "' has envelope points; ignored during stream copy.");
            }
            if (mediaDuration.has_value() && clip.sequenceDuration() > 0.0) {
                const double diff = std::abs(clip.sequenceDuration() - *mediaDuration);
                if (diff > kDurationMismatchToleranceSec) {
                    std::ostringstream oss;
                    oss << std::fixed << std::setprecision(2)
                        << "Clip '" << clip.name << "' sequence duration (" << clip.sequenceDuration()
                        << "s) differs from original media duration (" << *mediaDuration
                        << "s). Destructive Delete/Cut inside a clip breaks source timestamp mapping; "
                           "prefer Split + Trim/Delete Clip or Label Tracks.";
                    plan.warnings.push_back(oss.str());
                }
            }
            if (i > 0) {
                const double gap = clip.playStart() - sortedClips[i - 1].playEnd();
                if (gap > 0.05) {
                    std::ostringstream oss;
                    oss << std::fixed << std::setprecision(2)
                        << "Gap of " << gap << "s between clips on the timeline; "
                           "FFmpeg concat will join them back-to-back without silence.";
                    plan.warnings.push_back(oss.str());
                } else if (gap < -0.05) {
                    plan.warnings.push_back("Clips overlap on the timeline.");
                }
            }

            const double start = clip.sourceStart();
            double end = clip.sourceEnd();
            if (mediaDuration.has_value()) {
                end = std::min(end, *mediaDuration);
            }
            if (end - start > kMinSegmentSec) {
                plan.segments.push_back({start, end, clip.name});
            }
        }

        if (invert) {
            double dur = mediaDuration.value_or(0.0);
            if (dur <= 0.0) {
                for (const auto& c : sortedClips) {
                    dur = std::max(dur, c.sequenceDuration());
                }
            }
            if (dur <= 0.0) {
                plan.error = "Cannot invert segments without a known media duration.";
                return plan;
            }
            plan.segments = invertSegments(plan.segments, dur);
        }
    } else {
        if (firstLabels == nullptr) {
            plan.error = "Project contains no non-empty label track.";
            return plan;
        }
        if (nonEmptyLabelTracks > 1) {
            plan.warnings.push_back(
                "Multiple label tracks found; using '" + firstLabels->name + "'.");
        }
        auto labels = firstLabels->labels;
        std::sort(labels.begin(), labels.end(), [](const LabelData& a, const LabelData& b) {
            return a.start != b.start ? a.start < b.start : a.end < b.end;
        });
        plan.sourceDescription = "label track '" + firstLabels->name + "' (" +
                                 std::to_string(labels.size()) + " label(s))";

        const bool allPoints = std::all_of(
            labels.begin(), labels.end(), [](const LabelData& l) { return l.isPoint(); });

        if (allPoints) {
            if (invert) {
                plan.error = "Removing labeled regions requires region labels (start < end), not point labels.";
                return plan;
            }
            if (!mediaDuration.has_value() || *mediaDuration <= 0.0) {
                plan.error = "Point labels require a known media duration.";
                return plan;
            }
            if (labels[0].start > kMinSegmentSec) {
                plan.segments.push_back({0.0, std::min(labels[0].start, *mediaDuration), ""});
            }
            for (size_t i = 0; i < labels.size(); ++i) {
                const double s = std::clamp(labels[i].start, 0.0, *mediaDuration);
                const double nextS = (i + 1 < labels.size()) ? labels[i + 1].start : *mediaDuration;
                const double e = std::clamp(nextS, s, *mediaDuration);
                if (e - s > kMinSegmentSec) {
                    plan.segments.push_back({s, e, labels[i].title});
                }
            }
        } else {
            for (const auto& lbl : labels) {
                if (lbl.isPoint()) {
                    plan.warnings.push_back("Skipping point label '" + lbl.title + "' in region label track.");
                    continue;
                }
                const double s = std::max(0.0, lbl.start);
                double e = lbl.end;
                if (mediaDuration.has_value()) {
                    if (s >= *mediaDuration) {
                        continue;
                    }
                    e = std::min(e, *mediaDuration);
                }
                if (e - s > kMinSegmentSec) {
                    plan.segments.push_back({s, e, lbl.title});
                }
            }
            if (invert) {
                if (!mediaDuration.has_value() || *mediaDuration <= 0.0) {
                    plan.error = "Removing labeled regions requires a known media duration.";
                    return plan;
                }
                plan.segments = invertSegments(plan.segments, *mediaDuration);
            }
        }
    }

    if (plan.segments.empty()) {
        plan.error = "Resulting export plan has no non-empty segments.";
    }
    return plan;
}

std::string sanitizeFilename(const std::string& name, size_t maxLength) {
    static const std::string kBad = "<>:\"/\\|?*";
    std::string out;
    out.reserve(name.size());
    bool lastSpace = false;
    for (unsigned char ch : name) {
        if (ch < 32 || kBad.find(static_cast<char>(ch)) != std::string::npos) {
            out.push_back('_');
            lastSpace = false;
        } else if (std::isspace(ch)) {
            if (!lastSpace) {
                out.push_back(' ');
                lastSpace = true;
            }
        } else {
            out.push_back(static_cast<char>(ch));
            lastSpace = false;
        }
    }
    // Trim spaces and dots from both ends
    size_t start = 0;
    while (start < out.size() && (out[start] == ' ' || out[start] == '.')) {
        ++start;
    }
    size_t end = out.size();
    while (end > start && (out[end - 1] == ' ' || out[end - 1] == '.')) {
        --end;
    }
    out = out.substr(start, end - start);
    if (out.size() > maxLength) {
        out.resize(maxLength);
        while (!out.empty() && (out.back() == ' ' || out.back() == '.')) {
            out.pop_back();
        }
    }
    return out;
}

std::string formatTime(double seconds) {
    const bool neg = seconds < 0.0;
    const long long totalMs = static_cast<long long>(std::llround(std::abs(seconds) * 1000.0));
    const long long ms = totalMs % 1000;
    const long long totalS = totalMs / 1000;
    const long long s = totalS % 60;
    const long long totalM = totalS / 60;
    const long long m = totalM % 60;
    const long long h = totalM / 60;
    std::ostringstream oss;
    if (neg) {
        oss << '-';
    }
    if (h > 0) {
        oss << std::setfill('0') << std::setw(2) << h << ':';
    }
    oss << std::setfill('0') << std::setw(2) << m << ':'
        << std::setw(2) << s << '.' << std::setw(3) << ms;
    return oss.str();
}

std::string exportConcat(
    const MediaProbe& probe,
    const std::vector<Segment>& segments,
    const std::string& outputPath,
    const std::vector<std::pair<std::string, std::string>>& projectTags,
    bool applyProjectTags,
    const std::string& ffmpegBin) {
    if (segments.empty()) {
        return "No segments to export.";
    }

    std::error_code ec;
    const fs::path srcCanon = fs::weakly_canonical(probe.path, ec);
    const fs::path dstCanon = fs::weakly_canonical(outputPath, ec);
    if (!srcCanon.empty() && srcCanon == dstCanon) {
        return "Output path must differ from input media path.";
    }

    const fs::path outPath(outputPath);
    if (outPath.has_parent_path()) {
        fs::create_directories(outPath.parent_path(), ec);
    }

    const auto extraMeta = applyProjectTags ? mapProjectTags(projectTags)
                                            : std::vector<std::pair<std::string, std::string>>{};

    if (segments.size() == 1) {
        const auto args = buildExtractArgs(ffmpegBin, probe, segments[0], outputPath, extraMeta);
        const auto res = runProcess(args);
        if (res.exitCode != 0) {
            return "ffmpeg failed: " + trim(res.stderrText);
        }
        return {};
    }

    // Create temporary directory for intermediate stream-copied segments
    std::string tmpl = (fs::temp_directory_path(ec) / "aup_no_reencode_mod_XXXXXX").string();
    std::vector<char> tmplBuf(tmpl.begin(), tmpl.end());
    tmplBuf.push_back('\0');
    char* created = ::mkdtemp(tmplBuf.data());
    if (created == nullptr) {
        return "Failed to create temporary directory.";
    }
    const fs::path tmpDir(created);
    struct DirCleanup {
        fs::path dir;
        ~DirCleanup() {
            std::error_code cleanupEc;
            fs::remove_all(dir, cleanupEc);
        }
    } cleanup{tmpDir};

    std::string ext = outPath.extension().string();
    if (ext.empty()) {
        ext = fs::path(probe.path).extension().string();
    }

    std::vector<fs::path> segPaths;
    for (size_t i = 0; i < segments.size(); ++i) {
        std::ostringstream name;
        name << "seg_" << std::setfill('0') << std::setw(4) << (i + 1) << ext;
        const fs::path segFile = tmpDir / name.str();
        const auto args = buildExtractArgs(ffmpegBin, probe, segments[i], segFile.string(), {});
        const auto res = runProcess(args);
        if (res.exitCode != 0) {
            return "ffmpeg segment extract failed: " + trim(res.stderrText);
        }
        segPaths.push_back(segFile);
    }

    const fs::path concatFile = tmpDir / "concat.txt";
    {
        std::ofstream ofs(concatFile);
        for (const auto& sp : segPaths) {
            ofs << "file '" << escapeConcatPath(sp) << "'\n";
        }
    }

    std::vector<std::string> concatArgs = {
        ffmpegBin, "-hide_banner", "-loglevel", "warning", "-y",
        "-f", "concat", "-safe", "0", "-i", concatFile.string(),
        "-i", probe.path,
        "-map", "0",
        "-map_metadata", "1",
    };
    for (const auto& [k, v] : extraMeta) {
        concatArgs.push_back("-metadata");
        concatArgs.push_back(k + "=" + v);
    }
    concatArgs.push_back("-c");
    concatArgs.push_back("copy");
    concatArgs.push_back(outputPath);

    const auto res = runProcess(concatArgs);
    if (res.exitCode != 0) {
        return "ffmpeg concat failed: " + trim(res.stderrText);
    }
    return {};
}

std::pair<std::vector<std::string>, std::string> exportSplit(
    const MediaProbe& probe,
    const std::vector<Segment>& segments,
    const std::string& outputDir,
    const std::vector<std::pair<std::string, std::string>>& projectTags,
    bool applyProjectTags,
    const std::string& ffmpegBin) {
    std::vector<std::string> written;
    if (segments.empty()) {
        return {written, "No segments to export."};
    }

    std::error_code ec;
    const fs::path outDir(outputDir);
    fs::create_directories(outDir, ec);

    const fs::path srcPath(probe.path);
    const std::string ext = srcPath.extension().string();
    const std::string srcStem = srcPath.stem().string();
    const size_t width = std::max<size_t>(2, std::to_string(segments.size()).size());
    const auto baseMeta = applyProjectTags ? mapProjectTags(projectTags)
                                           : std::vector<std::pair<std::string, std::string>>{};

    std::set<std::string> usedLower;
    for (size_t i = 0; i < segments.size(); ++i) {
        const auto& seg = segments[i];
        const std::string safe = sanitizeFilename(seg.label);
        std::ostringstream base;
        if (!safe.empty()) {
            base << std::setfill('0') << std::setw(static_cast<int>(width)) << (i + 1) << '_' << safe;
        } else {
            base << srcStem << '_' << std::setfill('0') << std::setw(static_cast<int>(width)) << (i + 1);
        }
        std::string candidate = base.str() + ext;
        int suffix = 2;
        while (!usedLower.insert(toLower(candidate)).second) {
            candidate = base.str() + "_" + std::to_string(suffix++) + ext;
        }

        const fs::path outFile = outDir / candidate;
        auto segMeta = baseMeta;
        if (!seg.label.empty()) {
            segMeta.emplace_back("title", seg.label);
        }
        segMeta.emplace_back("track", std::to_string(i + 1) + "/" + std::to_string(segments.size()));

        const auto args = buildExtractArgs(ffmpegBin, probe, seg, outFile.string(), segMeta);
        const auto res = runProcess(args);
        if (res.exitCode != 0) {
            return {written, "ffmpeg split failed on " + outFile.string() + ": " + trim(res.stderrText)};
        }
        written.push_back(outFile.string());
    }
    return {written, {}};
}

} // namespace no_reencode
