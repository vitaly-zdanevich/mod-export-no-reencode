#pragma once

#include <cstdint>
#include <functional>
#include <optional>
#include <string>
#include <utility>
#include <vector>

namespace no_reencode {

enum class ExportMode {
    Auto,
    Clips,
    Labels,
};

struct ClipData {
    std::string name;
    double offset = 0.0;
    double trimLeft = 0.0;
    double trimRight = 0.0;
    int64_t numSamples = 0;
    double sampleRate = 0.0;
    int centShift = 0;
    double stretchRatio = 1.0;
    bool hasNonUnityEnvelope = false;
    std::vector<std::pair<double, double>> envelopePoints;
    double envelopeDefault = 1.0;

    double sequenceDuration() const {
        return sampleRate > 0.0 ? static_cast<double>(numSamples) / sampleRate : 0.0;
    }
    double sourceStart() const {
        return trimLeft > 0.0 ? trimLeft : 0.0;
    }
    double sourceEnd() const {
        const double end = sequenceDuration() - trimRight;
        const double start = sourceStart();
        return end > start ? end : start;
    }
    double playStart() const {
        return offset + trimLeft;
    }
    double playEnd() const {
        return offset + sequenceDuration() * stretchRatio - trimRight;
    }
};

struct TrackData {
    int index = 0;
    std::string name;
    double rate = 0.0;
    int channels = 1;
    bool mute = false;
    bool solo = false;
    double gain = 1.0;
    double pan = 0.0;
    std::vector<std::string> activeEffects;
    std::vector<ClipData> clips;
};

struct LabelData {
    double start = 0.0;
    double end = 0.0;
    std::string title;

    bool isPoint() const {
        const double d = end - start;
        return d < 1e-9 && d > -1e-9;
    }
};

struct LabelTrackData {
    int index = 0;
    std::string name;
    std::vector<LabelData> labels;
};

struct ProjectSnapshot {
    std::string projectName;
    std::string initialImportPath;
    std::vector<std::string> masterActiveEffects;
    std::vector<TrackData> waveTracks;
    std::vector<LabelTrackData> labelTracks;
    std::vector<std::pair<std::string, std::string>> tags;
    std::vector<std::string> undoDescriptions; // newest first
    std::vector<std::string> recentFiles;      // newest first
    std::vector<std::string> searchDirs;
};

struct Chapter {
    double start = 0.0;
    double end = 0.0;
    std::string title;

    double duration() const {
        return end > start ? (end - start) : 0.0;
    }
};

struct Segment {
    double start = 0.0;
    double end = 0.0;
    std::string label;
    bool isSilence = false;
    double timelineStart = 0.0;
    std::vector<std::pair<double, double>> envelopePoints;
    double envelopeDefault = 1.0;
    double envelopeOrigin = 0.0;

    double duration() const {
        return end > start ? (end - start) : 0.0;
    }
};

struct ExportPlan {
    ExportMode resolvedMode = ExportMode::Clips;
    std::string sourceDescription;
    std::vector<Segment> segments;
    std::vector<std::string> warnings;
    std::string error;
    bool hasDestructiveEditWarning = false;
    bool collapsedGaps = false;
    double trackGain = 1.0;
    bool hasEnvelopeGain = false;
    std::vector<Chapter> chapters;

    bool ok() const { return error.empty() && !segments.empty(); }
    double totalDuration() const {
        double total = 0.0;
        for (const auto& s : segments) {
            total += s.duration();
        }
        return total;
    }
};

struct MediaProbe {
    std::string path;
    std::optional<double> duration;
    bool hasAudio = false;
    bool hasRealVideo = false;
    bool hasAttachedPic = false;
    std::string audioCodec;
    int sampleRate = 0;
    int channels = 0;
    int64_t bitRate = 0;
    std::string sampleFmt;
    std::vector<std::pair<std::string, std::string>> existingTags;
    std::string error;

    bool ok() const { return error.empty() && hasAudio; }
};

struct DiscoveryResult {
    std::string path;
    std::string reason;
};

struct ExecResult {
    int exitCode = -1;
    std::string stdoutText;
    std::string stderrText;
};

ExecResult runProcess(const std::vector<std::string>& args);

std::vector<std::string> extractImportedPathsFromUndo(const std::vector<std::string>& descriptions);

MediaProbe probeMedia(const std::string& mediaPath, const std::string& ffprobeBin = "ffprobe");

std::optional<DiscoveryResult> discoverMediaFile(
    const ProjectSnapshot& snapshot,
    const std::string& ffprobeBin = "ffprobe");

ExportPlan buildExportPlan(
    const ProjectSnapshot& snapshot,
    std::optional<double> mediaDuration,
    ExportMode mode = ExportMode::Auto,
    bool invert = false,
    bool preserveGaps = true,
    const std::string& audioCodec = "",
    bool includeChapters = false);

std::string sanitizeFilename(const std::string& name, size_t maxLength = 80);

std::string formatTime(double seconds);

double linearGainToDb(double gain);

double evaluateEnvelopeGain(
    const std::vector<std::pair<double, double>>& points,
    double t,
    double defaultVal = 1.0);

double parseReplayGainDb(const std::vector<std::pair<std::string, std::string>>& tags);

double applyOpusOutputGain(
    const std::string& path,
    double gainDb,
    std::string* errorOut = nullptr);

int applyMp3GlobalGain(
    const std::string& path,
    const std::function<double(double)>& gainDbAt,
    std::string* errorOut = nullptr);

std::string generateSilenceFile(
    const MediaProbe& probe,
    double durationSec,
    const std::string& outputPath,
    const std::string& ffmpegBin = "ffmpeg");

std::string exportConcat(
    const MediaProbe& probe,
    const std::vector<Segment>& segments,
    const std::string& outputPath,
    const std::vector<std::pair<std::string, std::string>>& projectTags = {},
    bool applyProjectTags = false,
    const std::string& ffmpegBin = "ffmpeg",
    bool replaceMetadata = false,
    const std::vector<Chapter>& chapters = {},
    double gainDb = 0.0);

std::pair<std::vector<std::string>, std::string> exportSplit(
    const MediaProbe& probe,
    const std::vector<Segment>& segments,
    const std::string& outputDir,
    const std::vector<std::pair<std::string, std::string>>& projectTags = {},
    bool applyProjectTags = false,
    const std::string& ffmpegBin = "ffmpeg",
    bool replaceMetadata = false,
    double gainDb = 0.0);

} // namespace no_reencode
