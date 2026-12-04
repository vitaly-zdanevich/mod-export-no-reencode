#include "NoReencodeCore.h"

#include <cmath>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <string>

namespace fs = std::filesystem;

#define CHECK(cond)                                                                      \
    do {                                                                                 \
        if (!(cond)) {                                                                   \
            std::cerr << "FAIL at " << __FILE__ << ":" << __LINE__ << ": " #cond << "\n"; \
            return 1;                                                                    \
        }                                                                                \
    } while (0)

int main() {
    const fs::path fixtureMp3 =
        fs::path(__FILE__).parent_path().parent_path() / "tests" / "fixtures" / "audio.mp3";
    CHECK(fs::is_regular_file(fixtureMp3));

    // 1. UndoManager path extraction
    {
        const auto paths = no_reencode::extractImportedPathsFromUndo({
            "Split",
            "Imported '" + fixtureMp3.string() + "'",
            "Create Track",
        });
        CHECK(paths.size() == 1);
        CHECK(fs::weakly_canonical(paths[0]) == fs::weakly_canonical(fixtureMp3));
    }

    // 2. Media discovery via UndoManager (zero prompts, even if track was renamed)
    {
        no_reencode::ProjectSnapshot snap;
        snap.undoDescriptions = {"Imported '" + fixtureMp3.string() + "'"};
        no_reencode::TrackData td;
        td.name = "Renamed Track";
        td.rate = 44100.0;
        td.clips.push_back({"Renamed Clip", 0.0, 0.0, 0.0, 264600, 44100.0});
        snap.waveTracks.push_back(td);

        const auto found = no_reencode::discoverMediaFile(snap);
        CHECK(found.has_value());
        CHECK(fs::weakly_canonical(found->path) == fs::weakly_canonical(fixtureMp3));
        CHECK(found->reason.find("undo history") != std::string::npos);
    }

    // 3. Media discovery via RecentFiles + stem + duration
    {
        no_reencode::ProjectSnapshot snap;
        snap.recentFiles = {fixtureMp3.string()};
        no_reencode::TrackData td;
        td.name = "audio";
        td.rate = 44100.0;
        td.clips.push_back({"audio", 0.0, 0.0, 0.0, 264600, 44100.0});
        snap.waveTracks.push_back(td);

        const auto found = no_reencode::discoverMediaFile(snap);
        CHECK(found.has_value());
        CHECK(fs::weakly_canonical(found->path) == fs::weakly_canonical(fixtureMp3));
        CHECK(found->reason.find("RecentFiles") != std::string::npos);
    }

    // 4. Non-destructive clip planning + destructive mismatch warning
    {
        no_reencode::ProjectSnapshot snap;
        no_reencode::TrackData td;
        td.name = "audio";
        td.rate = 44100.0;
        // Keep [0..2] and [4..6] via trimLeft/trimRight
        td.clips.push_back({"Part 2", -2.0, 4.0, 0.0, 264600, 44100.0});
        td.clips.push_back({"Part 1", 0.0, 0.0, 4.0, 264600, 44100.0});
        snap.waveTracks.push_back(td);

        const auto plan = no_reencode::buildExportPlan(snap, 6.0, no_reencode::ExportMode::Clips, false);
        CHECK(plan.ok());
        CHECK(plan.warnings.empty());
        CHECK(plan.segments.size() == 2);
        CHECK(std::abs(plan.segments[0].start - 0.0) < 1e-3);
        CHECK(std::abs(plan.segments[0].end - 2.0) < 1e-3);
        CHECK(std::abs(plan.segments[1].start - 4.0) < 1e-3);
        CHECK(std::abs(plan.segments[1].end - 6.0) < 1e-3);
    }
    {
        no_reencode::ProjectSnapshot snap;
        no_reencode::TrackData td;
        td.name = "audio";
        td.rate = 44100.0;
        // Destructive cut shortened sequence to 4.0s vs 6.0s source
        td.clips.push_back({"Cut", 0.0, 0.0, 0.0, 176400, 44100.0});
        snap.waveTracks.push_back(td);

        const auto plan = no_reencode::buildExportPlan(snap, 6.0, no_reencode::ExportMode::Clips, false);
        CHECK(plan.ok());
        CHECK(!plan.warnings.empty());
        CHECK(plan.hasDestructiveEditWarning);
    }

    // 4b. Timeline gap preserved as silence without warning
    {
        no_reencode::ProjectSnapshot snap;
        no_reencode::TrackData td;
        td.name = "audio";
        td.rate = 44100.0;
        // Clip 1 plays [0..2], Clip 2 plays [4..6] -> 2.0s timeline gap
        td.clips.push_back({"Part 1", 0.0, 0.0, 4.0, 264600, 44100.0});
        td.clips.push_back({"Part 2", 0.0, 4.0, 0.0, 264600, 44100.0});
        snap.waveTracks.push_back(td);

        const auto plan = no_reencode::buildExportPlan(
            snap, 6.0, no_reencode::ExportMode::Clips, false, true);
        CHECK(plan.ok());
        CHECK(plan.warnings.empty());
        CHECK(!plan.hasDestructiveEditWarning);
        CHECK(!plan.collapsedGaps);
        CHECK(plan.segments.size() == 3);
        CHECK(!plan.segments[0].isSilence);
        CHECK(plan.segments[1].isSilence);
        CHECK(std::abs(plan.segments[1].duration() - 2.0) < 1e-3);
        CHECK(!plan.segments[2].isSilence);

        const auto collapsed = no_reencode::buildExportPlan(
            snap, 6.0, no_reencode::ExportMode::Clips, false, false);
        CHECK(collapsed.ok());
        CHECK(collapsed.warnings.empty());
        CHECK(collapsed.collapsedGaps);
        CHECK(collapsed.segments.size() == 2);
    }

    // 5. Labels + invert planning
    {
        no_reencode::ProjectSnapshot snap;
        no_reencode::LabelTrackData lt;
        lt.name = "Cuts";
        lt.labels.push_back({2.0, 4.0, "Middle"});
        snap.labelTracks.push_back(lt);

        const auto plan = no_reencode::buildExportPlan(snap, 6.0, no_reencode::ExportMode::Labels, true);
        CHECK(plan.ok());
        CHECK(plan.segments.size() == 2);
        CHECK(std::abs(plan.segments[0].start - 0.0) < 1e-3);
        CHECK(std::abs(plan.segments[0].end - 2.0) < 1e-3);
        CHECK(std::abs(plan.segments[1].start - 4.0) < 1e-3);
        CHECK(std::abs(plan.segments[1].end - 6.0) < 1e-3);
    }

    // 6. Real FFmpeg -c copy E2E test on checked-in audio.mp3 (concat + split)
    {
        const auto probe = no_reencode::probeMedia(fixtureMp3.string());
        CHECK(probe.ok());
        CHECK(probe.audioCodec == "mp3");
        CHECK(probe.sampleRate == 44100);
        CHECK(probe.channels == 1);
        CHECK(probe.bitRate >= 60000);
        CHECK(probe.duration.has_value());
        CHECK(std::abs(*probe.duration - 6.0) < 0.1);

        std::string tmpl = (fs::temp_directory_path() / "no_reencode_cpp_test_XXXXXX").string();
        std::vector<char> buf(tmpl.begin(), tmpl.end());
        buf.push_back('\0');
        char* dirPtr = ::mkdtemp(buf.data());
        CHECK(dirPtr != nullptr);
        const fs::path tmpDir(dirPtr);

        const fs::path outConcat = tmpDir / "out.mp3";
        const std::vector<no_reencode::Segment> segs = {
            {0.0, 2.0, "Part 1", false},
            {4.0, 6.0, "Part 2", false},
        };
        const std::string err = no_reencode::exportConcat(
            probe, segs, outConcat.string(), {{"TITLE", "C++ No Re-encode"}}, true);
        CHECK(err.empty());
        const auto outProbe = no_reencode::probeMedia(outConcat.string());
        CHECK(outProbe.ok());
        CHECK(outProbe.audioCodec == "mp3");
        CHECK(outProbe.duration.has_value());
        CHECK(std::abs(*outProbe.duration - 4.0) < 0.15);

        // Real MP3 concat WITH 2.0s silence gap between clips + replaceMetadata
        const fs::path outWithGap = tmpDir / "out_gap.mp3";
        const std::vector<no_reencode::Segment> gapSegs = {
            {0.0, 2.0, "Part 1", false},
            {0.0, 2.0, "silence", true},
            {4.0, 6.0, "Part 2", false},
        };
        const std::string gapErr = no_reencode::exportConcat(
            probe, gapSegs, outWithGap.string(), {{"TITLE", "C++ Gap Silence"}}, true, "ffmpeg", true);
        CHECK(gapErr.empty());
        const auto gapProbe = no_reencode::probeMedia(outWithGap.string());
        CHECK(gapProbe.ok());
        CHECK(gapProbe.audioCodec == "mp3");
        CHECK(gapProbe.duration.has_value());
        CHECK(std::abs(*gapProbe.duration - 6.0) < 0.15);

        // Verify replaceMetadata wrote TITLE and removed original ARTIST tag
        const auto tagCheck = no_reencode::runProcess({
            "ffprobe", "-v", "error", "-show_entries", "format_tags",
            "-of", "default=noprint_wrappers=1", outWithGap.string(),
        });
        CHECK(tagCheck.exitCode == 0);
        CHECK(tagCheck.stdoutText.find("C++ Gap Silence") != std::string::npos);
        CHECK(tagCheck.stdoutText.find("Fixture Artist") == std::string::npos);

        const fs::path splitDir = tmpDir / "splits";
        const auto [files, splitErr] = no_reencode::exportSplit(probe, segs, splitDir.string());
        CHECK(splitErr.empty());
        CHECK(files.size() == 2);
        for (const auto& f : files) {
            const auto sp = no_reencode::probeMedia(f);
            CHECK(sp.ok());
            CHECK(sp.audioCodec == "mp3");
            CHECK(sp.duration.has_value());
            CHECK(std::abs(*sp.duration - 2.0) < 0.15);
        }

        // 7. Real Ogg Vorbis E2E test: packet-accurate single-segment trim + clean concat
        {
            const fs::path srcOgg = tmpDir / "src.ogg";
            bool madeOgg = false;
            const std::vector<std::vector<std::string>> encCandidates = {
                {"-c:a", "libvorbis"},
                {"-c:a", "vorbis", "-strict", "-2"},
            };
            for (const auto& enc : encCandidates) {
                std::vector<std::string> cmd = {
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
                    "-ac", "2",
                };
                cmd.insert(cmd.end(), enc.begin(), enc.end());
                cmd.push_back(srcOgg.string());
                if (no_reencode::runProcess(cmd).exitCode == 0 && fs::is_regular_file(srcOgg)) {
                    madeOgg = true;
                    break;
                }
            }
            if (madeOgg) {
                const auto oggProbe = no_reencode::probeMedia(srcOgg.string());
                CHECK(oggProbe.ok());
                CHECK(oggProbe.audioCodec == "vorbis");

                const fs::path trimmedOgg = tmpDir / "trimmed.ogg";
                const std::string trimErr = no_reencode::exportConcat(
                    oggProbe, {{5.0, 12.0, "Middle", false}}, trimmedOgg.string(), {}, false);
                CHECK(trimErr.empty());
                const auto trimmedProbe = no_reencode::probeMedia(trimmedOgg.string());
                CHECK(trimmedProbe.ok());
                CHECK(trimmedProbe.duration.has_value());
                // Output-side -ss / -t achieves packet-level precision (~10ms), not ~0.5-1s Ogg page snaps
                CHECK(std::abs(*trimmedProbe.duration - 7.0) < 0.1);

                const fs::path concatOgg = tmpDir / "concat.ogg";
                const std::string concatErr = no_reencode::exportConcat(
                    oggProbe, {{3.0, 7.0, "A", false}, {13.0, 17.0, "B", false}}, concatOgg.string(), {}, false);
                CHECK(concatErr.empty());
                const auto concatProbe = no_reencode::probeMedia(concatOgg.string());
                CHECK(concatProbe.ok());
                CHECK(concatProbe.duration.has_value());
                CHECK(std::abs(*concatProbe.duration - 8.0) < 0.15);
                const auto decRes = no_reencode::runProcess({
                    "ffmpeg", "-v", "error", "-i", concatOgg.string(), "-f", "null", "-",
                });
                CHECK(decRes.exitCode == 0);
                CHECK(decRes.stderrText.empty());
            }
        }

        std::error_code ec;
        fs::remove_all(tmpDir, ec);
    }

    std::cout << "All NoReencodeCore C++ unit + real MP3/Ogg E2E tests passed!\n";
    return 0;
}
