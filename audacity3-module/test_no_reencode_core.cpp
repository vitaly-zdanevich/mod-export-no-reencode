#include "NoReencodeCore.h"

#include <cmath>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <string>

namespace fs = std::filesystem;

namespace {

no_reencode::ClipData mkClip(
    std::string name,
    double offset,
    double trimLeft,
    double trimRight,
    int64_t numSamples,
    double sampleRate) {
    no_reencode::ClipData c;
    c.name = std::move(name);
    c.offset = offset;
    c.trimLeft = trimLeft;
    c.trimRight = trimRight;
    c.numSamples = numSamples;
    c.sampleRate = sampleRate;
    return c;
}

no_reencode::Segment mkSeg(double start, double end, std::string label, bool isSilence = false) {
    no_reencode::Segment s;
    s.start = start;
    s.end = end;
    s.label = std::move(label);
    s.isSilence = isSilence;
    s.timelineStart = start;
    return s;
}

} // namespace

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
        td.clips.push_back(mkClip("Renamed Clip", 0.0, 0.0, 0.0, 264600, 44100.0));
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
        td.clips.push_back(mkClip("audio", 0.0, 0.0, 0.0, 264600, 44100.0));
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
        td.clips.push_back(mkClip("Part 2", -2.0, 4.0, 0.0, 264600, 44100.0));
        td.clips.push_back(mkClip("Part 1", 0.0, 0.0, 4.0, 264600, 44100.0));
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
        td.clips.push_back(mkClip("Cut", 0.0, 0.0, 0.0, 176400, 44100.0));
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
        td.clips.push_back(mkClip("Part 1", 0.0, 0.0, 4.0, 264600, 44100.0));
        td.clips.push_back(mkClip("Part 2", 0.0, 4.0, 0.0, 264600, 44100.0));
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
            mkSeg(0.0, 2.0, "Part 1"),
            mkSeg(4.0, 6.0, "Part 2"),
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
            mkSeg(0.0, 2.0, "Part 1"),
            mkSeg(0.0, 2.0, "silence", true),
            mkSeg(4.0, 6.0, "Part 2"),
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
                    oggProbe, {mkSeg(5.0, 12.0, "Middle")}, trimmedOgg.string(), {}, false);
                CHECK(trimErr.empty());
                const auto trimmedProbe = no_reencode::probeMedia(trimmedOgg.string());
                CHECK(trimmedProbe.ok());
                CHECK(trimmedProbe.duration.has_value());
                // Output-side -ss / -t achieves packet-level precision (~10ms), not ~0.5-1s Ogg page snaps
                CHECK(std::abs(*trimmedProbe.duration - 7.0) < 0.1);

                const fs::path concatOgg = tmpDir / "concat.ogg";
                const std::string concatErr = no_reencode::exportConcat(
                    oggProbe, {mkSeg(3.0, 7.0, "A"), mkSeg(13.0, 17.0, "B")}, concatOgg.string(), {}, false);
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

        // 8. Lossless MP3 global_gain + envelope fade-in + chapters E2E
        {
            auto measureMeanDb = [](const std::string& path, double ss, double dur) -> double {
                const auto r = no_reencode::runProcess({
                    "ffmpeg", "-hide_banner", "-v", "info",
                    "-i", path, "-ss", std::to_string(ss), "-t", std::to_string(dur),
                    "-af", "volumedetect", "-f", "null", "-",
                });
                const size_t pos = r.stderrText.find("mean_volume:");
                if (pos == std::string::npos) {
                    return -999.0;
                }
                return std::stod(r.stderrText.substr(pos + 12));
            };

            const double origDb = measureMeanDb(fixtureMp3.string(), 0.2, 1.5);
            CHECK(origDb > -40.0);

            // Constant -6 dB via MP3 global_gain
            const fs::path mp3Quiet = tmpDir / "quiet.mp3";
            const std::string qErr = no_reencode::exportConcat(
                probe, {mkSeg(0.0, 6.0, "All")}, mp3Quiet.string(), {}, false, "ffmpeg", false, {}, -6.0);
            CHECK(qErr.empty());
            const double quietDb = measureMeanDb(mp3Quiet.string(), 0.2, 1.5);
            CHECK(std::abs((quietDb - origDb) - (-6.02)) < 0.4);

            // Fade-in envelope on MP3 clip + chapters mapped across cut clips
            no_reencode::ProjectSnapshot snap;
            no_reencode::TrackData td;
            td.name = "audio";
            td.rate = 44100.0;
            td.gain = 1.0;
            no_reencode::ClipData c1;
            c1.name = "Part 1";
            c1.offset = 0.0;
            c1.trimLeft = 0.0;
            c1.trimRight = 4.0;
            c1.numSamples = 264600;
            c1.sampleRate = 44100.0;
            c1.hasNonUnityEnvelope = true;
            c1.envelopePoints = {{0.0, 0.125}, {2.0, 1.0}};
            no_reencode::ClipData c2;
            c2.name = "Part 2";
            c2.offset = 0.0;
            c2.trimLeft = 4.0;
            c2.trimRight = 0.0;
            c2.numSamples = 264600;
            c2.sampleRate = 44100.0;
            td.clips.push_back(c1);
            td.clips.push_back(c2);
            snap.waveTracks.push_back(td);

            no_reencode::LabelTrackData lt;
            lt.name = "Chapters";
            lt.labels = {{0.0, 0.0, "Intro"}, {4.0, 4.0, "Outro"}};
            snap.labelTracks.push_back(lt);

            const auto plan = no_reencode::buildExportPlan(
                snap, 6.0, no_reencode::ExportMode::Clips, false, false, "mp3", true);
            CHECK(plan.ok());
            CHECK(plan.warnings.empty());
            CHECK(plan.hasEnvelopeGain);
            CHECK(plan.chapters.size() == 2);
            CHECK(std::abs(plan.chapters[0].start - 0.0) < 1e-3);
            CHECK(std::abs(plan.chapters[1].start - 2.0) < 1e-3);
            CHECK(plan.chapters[1].title == "Outro");

            const fs::path mp3EnvCh = tmpDir / "env_chapters.mp3";
            const std::string ecErr = no_reencode::exportConcat(
                probe, plan.segments, mp3EnvCh.string(), {}, false, "ffmpeg", false, plan.chapters, 0.0);
            CHECK(ecErr.empty());
            const double earlyDb = measureMeanDb(mp3EnvCh.string(), 0.1, 0.4);
            const double lateDb = measureMeanDb(mp3EnvCh.string(), 1.5, 0.4);
            CHECK(earlyDb < lateDb - 5.0);

            const auto chRes = no_reencode::runProcess({
                "ffprobe", "-v", "error", "-show_chapters", "-of", "default=noprint_wrappers=1",
                mp3EnvCh.string(),
            });
            CHECK(chRes.exitCode == 0);
            CHECK(chRes.stdoutText.find("TAG:title=Intro") != std::string::npos);
            CHECK(chRes.stdoutText.find("TAG:title=Outro") != std::string::npos);

            // 9. OpusHead output_gain E2E
            const fs::path srcOpus = tmpDir / "src.opus";
            bool madeOpus = false;
            for (const auto& enc : std::vector<std::vector<std::string>>{
                     {"-c:a", "libopus"}, {"-c:a", "opus", "-strict", "-2"}}) {
                std::vector<std::string> cmd = {
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                    "-af", "volume=-12dB",
                };
                cmd.insert(cmd.end(), enc.begin(), enc.end());
                cmd.push_back(srcOpus.string());
                if (no_reencode::runProcess(cmd).exitCode == 0 && fs::is_regular_file(srcOpus)) {
                    madeOpus = true;
                    break;
                }
            }
            if (madeOpus) {
                const auto opusProbe = no_reencode::probeMedia(srcOpus.string());
                CHECK(opusProbe.ok());
                CHECK(opusProbe.audioCodec == "opus");
                const double opusOrig = measureMeanDb(srcOpus.string(), 0.4, 3.0);
                const fs::path opusQuiet = tmpDir / "quiet.opus";
                const std::string opErr = no_reencode::exportConcat(
                    opusProbe, {mkSeg(0.0, *opusProbe.duration, "All")},
                    opusQuiet.string(), {}, false, "ffmpeg", false, {}, -6.0);
                CHECK(opErr.empty());
                const double opusAfter = measureMeanDb(opusQuiet.string(), 0.4, 3.0);
                CHECK(std::abs((opusAfter - opusOrig) - (-6.0)) < 0.3);
            }

            // 10. ReplayGain tag stacking on M4A
            const fs::path srcM4a = tmpDir / "src_rg.m4a";
            if (no_reencode::runProcess({
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                    "-movflags", "use_metadata_tags",
                    "-metadata", "REPLAYGAIN_TRACK_GAIN=-2.00 dB",
                    "-c:a", "aac", srcM4a.string(),
                }).exitCode == 0) {
                const auto m4aProbe = no_reencode::probeMedia(srcM4a.string());
                CHECK(m4aProbe.ok());
                CHECK(std::abs(no_reencode::parseReplayGainDb(m4aProbe.existingTags) - (-2.0)) < 1e-3);
                const fs::path outM4a = tmpDir / "out_rg.m4a";
                const std::string rgErr = no_reencode::exportConcat(
                    m4aProbe, {mkSeg(0.0, *m4aProbe.duration, "All")},
                    outM4a.string(), {}, false, "ffmpeg", false, {}, -3.5);
                CHECK(rgErr.empty());
                const auto outM4aProbe = no_reencode::probeMedia(outM4a.string());
                CHECK(outM4aProbe.ok());
                CHECK(std::abs(no_reencode::parseReplayGainDb(outM4aProbe.existingTags) - (-5.5)) < 1e-2);
            }
        }

        std::error_code ec;
        fs::remove_all(tmpDir, ec);
    }

    std::cout << "All NoReencodeCore C++ unit + real MP3/Ogg/Opus/M4A E2E tests passed!\n";
    return 0;
}
