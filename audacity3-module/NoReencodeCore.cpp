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
constexpr double kGapThresholdSec = 0.02;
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

Segment makeSegment(double start, double end, std::string label = "", bool isSilence = false) {
    Segment seg;
    seg.start = start;
    seg.end = end;
    seg.label = std::move(label);
    seg.isSilence = isSilence;
    seg.timelineStart = start;
    return seg;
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
        return {makeSegment(0.0, mediaDuration)};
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
            kept.push_back(makeSegment(cursor, s));
        }
        cursor = std::max(cursor, e);
    }
    if (mediaDuration - cursor > kMinSegmentSec) {
        kept.push_back(makeSegment(cursor, mediaDuration));
    }
    return kept;
}

bool useOutputSideSeek(const MediaProbe& probe) {
    if (probe.hasRealVideo) {
        return false;
    }
    const std::string codec = toLower(probe.audioCodec);
    if (codec == "vorbis" || codec == "opus") {
        return true;
    }
    const std::string ext = toLower(fs::path(probe.path).extension().string());
    return ext == ".ogg" || ext == ".oga" || ext == ".opus";
}

bool isMp4FamilyPath(const std::string& pathStr) {
    const std::string ext = toLower(fs::path(pathStr).extension().string());
    return ext == ".m4a" || ext == ".mp4" || ext == ".m4b" || ext == ".m4v" || ext == ".mov";
}

bool usesVorbisCommentChapters(const MediaProbe& probe) {
    const std::string codec = toLower(probe.audioCodec);
    return codec == "vorbis" || codec == "flac";
}

std::string escapeFfmetadataValue(const std::string& val) {
    std::string out;
    out.reserve(val.size() + 8);
    for (char ch : val) {
        if (ch == '\\' || ch == '=' || ch == ';' || ch == '#') {
            out.push_back('\\');
            out.push_back(ch);
        } else if (ch == '\n') {
            out += "\\\n";
        } else if (ch != '\r') {
            out.push_back(ch);
        }
    }
    return out;
}

std::string formatFfmetadataChapters(const std::vector<Chapter>& chapters) {
    std::ostringstream oss;
    oss << ";FFMETADATA1\n";
    for (size_t i = 0; i < chapters.size(); ++i) {
        const auto& ch = chapters[i];
        const int64_t startMs = std::max<int64_t>(0, static_cast<int64_t>(std::llround(ch.start * 1000.0)));
        const int64_t endMs =
            std::max<int64_t>(startMs + 1, static_cast<int64_t>(std::llround(ch.end * 1000.0)));
        const std::string title = trim(ch.title).empty() ? ("Chapter " + std::to_string(i + 1)) : trim(ch.title);
        oss << "[CHAPTER]\n"
            << "TIMEBASE=1/1000\n"
            << "START=" << startMs << "\n"
            << "END=" << endMs << "\n"
            << "title=" << escapeFfmetadataValue(title) << "\n";
    }
    return oss.str();
}

std::string formatVorbisChapterTs(double seconds) {
    const int64_t totalMs = std::max<int64_t>(0, static_cast<int64_t>(std::llround(seconds * 1000.0)));
    const int64_t ms = totalMs % 1000;
    const int64_t totalSec = totalMs / 1000;
    const int64_t sec = totalSec % 60;
    const int64_t totalMin = totalSec / 60;
    const int64_t mins = totalMin % 60;
    const int64_t hours = totalMin / 60;
    std::ostringstream oss;
    oss << std::setfill('0') << std::setw(2) << hours << ':'
        << std::setw(2) << mins << ':'
        << std::setw(2) << sec << '.'
        << std::setw(3) << ms;
    return oss.str();
}

std::vector<std::pair<std::string, std::string>> buildVorbisCommentChapterTags(
    const std::vector<Chapter>& chapters) {
    std::vector<std::pair<std::string, std::string>> tags;
    for (size_t i = 0; i < chapters.size(); ++i) {
        std::ostringstream num;
        num << std::setfill('0') << std::setw(3) << (i + 1);
        const std::string title =
            trim(chapters[i].title).empty() ? ("Chapter " + std::to_string(i + 1)) : trim(chapters[i].title);
        tags.emplace_back("CHAPTER" + num.str(), formatVorbisChapterTs(chapters[i].start));
        tags.emplace_back("CHAPTER" + num.str() + "NAME", title);
    }
    return tags;
}

std::vector<std::pair<std::string, std::string>> buildReplayGainTags(
    const MediaProbe& probe,
    double gainDb) {
    const std::string codec = toLower(probe.audioCodec);
    if (std::abs(gainDb) <= 0.01 || codec.empty() || codec == "opus" || codec == "mp3") {
        return {};
    }
    const double totalDb = parseReplayGainDb(probe.existingTags) + gainDb;
    std::ostringstream oss;
    oss << std::fixed << std::setprecision(2) << (totalDb >= 0.0 ? "+" : "") << totalDb << " dB";
    return {{"REPLAYGAIN_TRACK_GAIN", oss.str()}};
}

void appendCustomTags(
    std::vector<std::string>& args,
    const MediaProbe& probe,
    const std::string& outputPath,
    const std::vector<std::pair<std::string, std::string>>& customTags) {
    if (customTags.empty()) {
        return;
    }
    if (isMp4FamilyPath(outputPath)) {
        args.push_back("-movflags");
        args.push_back("use_metadata_tags");
    }
    const std::string metaFlag =
        (toLower(probe.audioCodec) == "vorbis") ? "-metadata:s:a:0" : "-metadata";
    for (const auto& [k, v] : customTags) {
        args.push_back(metaFlag);
        args.push_back(k + "=" + v);
    }
}

std::vector<std::string> buildExtractArgs(
    const std::string& ffmpegBin,
    const MediaProbe& probe,
    const Segment& seg,
    const std::string& outputPath,
    const std::vector<std::pair<std::string, std::string>>& extraMetadata,
    bool isIntermediate = false,
    bool replaceMetadata = false,
    const std::vector<std::pair<std::string, std::string>>& customMetadata = {},
    const std::string& chaptersFile = "") {
    std::vector<std::string> args = {
        ffmpegBin, "-hide_banner", "-loglevel", "warning", "-y",
    };
    const bool needStart = seg.start > kEndEpsilonSec;
    const bool needEnd = !probe.duration.has_value() || seg.end < (*probe.duration - kEndEpsilonSec);
    const bool outputSeek = useOutputSideSeek(probe);
    const bool hasChaptersFile = !chaptersFile.empty() && !isIntermediate;

    if (!outputSeek) {
        if (needStart) {
            args.push_back("-ss");
            args.push_back(formatSecondsFixed(seg.start));
        }
        if (needEnd) {
            args.push_back("-to");
            args.push_back(formatSecondsFixed(seg.end));
        }
    }
    args.push_back("-i");
    args.push_back(probe.path);

    if (hasChaptersFile) {
        args.push_back("-f");
        args.push_back("ffmetadata");
        args.push_back("-i");
        args.push_back(chaptersFile);
    }

    if (outputSeek) {
        // Output-side -ss / -t for Ogg audio gives packet-level precision
        // instead of snapping to coarse Ogg page boundaries (~0.5-1s for Vorbis).
        if (needStart) {
            args.push_back("-ss");
            args.push_back(formatSecondsFixed(seg.start));
        }
        if (needEnd) {
            args.push_back("-t");
            args.push_back(formatSecondsFixed(seg.duration()));
        }
    }

    appendStreamMapArgs(probe, args);
    if (!isIntermediate) {
        args.push_back("-map_metadata");
        args.push_back(replaceMetadata ? "-1" : "0");
    }
    if (hasChaptersFile) {
        args.push_back("-map_chapters");
        args.push_back("1");
    }
    for (const auto& [k, v] : extraMetadata) {
        args.push_back("-metadata");
        args.push_back(k + "=" + v);
    }
    if (!isIntermediate) {
        appendCustomTags(args, probe, outputPath, customMetadata);
    }
    args.push_back("-c");
    args.push_back("copy");
    if (isIntermediate && toLower(fs::path(outputPath).extension().string()) == ".mp3") {
        args.push_back("-write_xing");
        args.push_back("0");
        args.push_back("-id3v2_version");
        args.push_back("0");
    }
    args.push_back("-avoid_negative_ts");
    args.push_back("make_zero");
    args.push_back(outputPath);
    return args;
}

std::string applyPostExportGain(
    const MediaProbe& probe,
    const std::vector<Segment>& segments,
    const std::string& outputPath,
    double gainDb) {
    const std::string codec = toLower(probe.audioCodec);
    bool hasEnv = false;
    for (const auto& s : segments) {
        if (!s.isSilence && !s.envelopePoints.empty()) {
            hasEnv = true;
            break;
        }
    }

    if (codec == "opus" && std::abs(gainDb) > 0.005) {
        std::string err;
        applyOpusOutputGain(outputPath, gainDb, &err);
        return err;
    }

    if (codec == "mp3" && (std::abs(gainDb) > 0.005 || hasEnv)) {
        struct OutSpan {
            double outStart;
            double outEnd;
            const Segment* seg;
        };
        std::vector<OutSpan> spans;
        double cursor = 0.0;
        for (const auto& seg : segments) {
            const double d = seg.duration();
            if (d > 0.0) {
                spans.push_back({cursor, cursor + d, &seg});
                cursor += d;
            }
        }
        auto gainAt = [&](double tOut) -> double {
            for (size_t i = 0; i < spans.size(); ++i) {
                if (tOut < spans[i].outEnd || i + 1 == spans.size()) {
                    const Segment& seg = *spans[i].seg;
                    if (seg.isSilence) {
                        return 0.0;
                    }
                    double envDb = 0.0;
                    if (!seg.envelopePoints.empty()) {
                        const double tEnv = seg.envelopeOrigin + std::max(0.0, tOut - spans[i].outStart);
                        const double val = evaluateEnvelopeGain(seg.envelopePoints, tEnv, seg.envelopeDefault);
                        envDb = linearGainToDb(val);
                    }
                    return gainDb + envDb;
                }
            }
            return gainDb;
        };
        std::string err;
        applyMp3GlobalGain(outputPath, gainAt, &err);
        return err;
    }

    return {};
}

std::vector<Chapter> buildChaptersFromLabels(
    const LabelTrackData& labelTrack,
    const std::vector<Segment>& segments,
    double totalOutputDuration) {
    auto labels = labelTrack.labels;
    std::sort(labels.begin(), labels.end(), [](const LabelData& a, const LabelData& b) {
        return a.start != b.start ? a.start < b.start : a.end < b.end;
    });
    if (labels.empty() || totalOutputDuration <= kMinSegmentSec) {
        return {};
    }

    struct Span {
        double tl0;
        double tl1;
        double out0;
        double out1;
    };
    std::vector<Span> spans;
    double outCursor = 0.0;
    for (const auto& seg : segments) {
        const double dur = seg.duration();
        if (dur <= 0.0) {
            continue;
        }
        const double tl0 = seg.timelineStart;
        spans.push_back({tl0, tl0 + dur, outCursor, outCursor + dur});
        outCursor += dur;
    }

    auto mapTime = [&](double t) -> double {
        if (spans.empty()) {
            return std::clamp(t, 0.0, totalOutputDuration);
        }
        if (t <= spans.front().tl0) {
            return spans.front().out0;
        }
        double prevOutEnd = spans.front().out0;
        for (const auto& sp : spans) {
            if (t >= sp.tl0 && t <= sp.tl1) {
                return sp.out0 + (t - sp.tl0);
            }
            if (t < sp.tl0) {
                return prevOutEnd;
            }
            prevOutEnd = sp.out1;
        }
        return totalOutputDuration;
    };

    std::vector<Chapter> chapters;
    for (size_t i = 0; i < labels.size(); ++i) {
        const double chStart = mapTime(labels[i].start);
        double chEnd = totalOutputDuration;
        if (labels[i].isPoint()) {
            if (i + 1 < labels.size()) {
                chEnd = mapTime(labels[i + 1].start);
            }
        } else {
            chEnd = mapTime(labels[i].end);
        }
        if (chEnd - chStart > kMinSegmentSec) {
            chapters.push_back({chStart, chEnd, labels[i].title});
        }
    }
    return chapters;
}

void upsertMetadata(
    std::vector<std::pair<std::string, std::string>>& meta,
    const std::string& key,
    const std::string& value) {
    const std::string targetLower = toLower(key);
    for (auto& entry : meta) {
        if (toLower(entry.first) == targetLower) {
            entry.second = value;
            return;
        }
    }
    meta.emplace_back(key, value);
}

bool writeSilentMp3File(
    const fs::path& path,
    double durationSec,
    int sampleRate,
    int channels,
    int64_t bitRate) {
    int sr = sampleRate;
    int ver = 3;
    int srIdx = 0;
    int spf = 1152;
    switch (sr) {
        case 44100: ver = 3; srIdx = 0; spf = 1152; break;
        case 48000: ver = 3; srIdx = 1; spf = 1152; break;
        case 32000: ver = 3; srIdx = 2; spf = 1152; break;
        case 22050: ver = 2; srIdx = 0; spf = 576; break;
        case 24000: ver = 2; srIdx = 1; spf = 576; break;
        case 16000: ver = 2; srIdx = 2; spf = 576; break;
        case 11025: ver = 0; srIdx = 0; spf = 576; break;
        case 12000: ver = 0; srIdx = 1; spf = 576; break;
        case 8000:  ver = 0; srIdx = 2; spf = 576; break;
        default:    sr = 44100; ver = 3; srIdx = 0; spf = 1152; break;
    }

    static constexpr int kMpeg1Bitrates[15] = {
        0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320,
    };
    static constexpr int kMpeg2Bitrates[15] = {
        0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160,
    };
    const int* brTable = (ver == 3) ? kMpeg1Bitrates : kMpeg2Bitrates;
    const int minIdx = (ver == 3) ? 1 : 2;
    const int targetKbps =
        bitRate > 0 ? static_cast<int>(bitRate / 1000) : ((ver == 3) ? 128 : 64);

    int brIdx = minIdx;
    int bestDiff = std::abs(brTable[minIdx] - targetKbps);
    for (int i = minIdx + 1; i < 15; ++i) {
        const int diff = std::abs(brTable[i] - targetKbps);
        if (diff < bestDiff) {
            bestDiff = diff;
            brIdx = i;
        }
    }

    const int frameBytes = (spf / 8) * (brTable[brIdx] * 1000) / sr;
    if (frameBytes < 4) {
        return false;
    }

    std::vector<uint8_t> frame(static_cast<size_t>(frameBytes), 0);
    frame[0] = 0xFF;
    frame[1] = static_cast<uint8_t>(0xE0 | (ver << 3) | (1 << 1) | 1);
    frame[2] = static_cast<uint8_t>((brIdx << 4) | (srIdx << 2));
    frame[3] = (channels == 1) ? 0xC0 : 0x00;

    const long long rounded =
        std::llround((durationSec > 0.0 ? durationSec : 0.0) * static_cast<double>(sr) / spf);
    const size_t nFrames = static_cast<size_t>(std::max<long long>(1, rounded));

    std::ofstream ofs(path, std::ios::binary | std::ios::trunc);
    if (!ofs) {
        return false;
    }
    for (size_t i = 0; i < nFrames; ++i) {
        ofs.write(reinterpret_cast<const char*>(frame.data()), static_cast<std::streamsize>(frame.size()));
    }
    return ofs.good();
}

std::string channelLayoutArg(int channels) {
    if (channels == 1) {
        return "mono";
    }
    if (channels <= 0 || channels == 2) {
        return "stereo";
    }
    return std::to_string(channels) + "c";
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
        "format=duration,bit_rate:format_tags:stream=codec_type,codec_name,sample_rate,channels,bit_rate,sample_fmt:stream_disposition=attached_pic:stream_tags",
        "-of",
        "default=noprint_wrappers=0",
        mediaPath,
    });
    if (res.exitCode != 0) {
        probe.error = "ffprobe failed: " + trim(res.stderrText);
        return probe;
    }

    // Parse [STREAM] / [FORMAT] blocks from ffprobe default output
    std::istringstream iss(res.stdoutText);
    std::string line;
    enum class Section { None, Stream, Format };
    Section section = Section::None;
    std::string currentCodecType;
    std::string currentCodecName;
    int currentSampleRate = 0;
    int currentChannels = 0;
    int64_t currentBitRate = 0;
    std::string currentSampleFmt;
    bool currentAttachedPic = false;
    int64_t formatBitRate = 0;

    auto flushStream = [&]() {
        if (currentCodecType == "audio") {
            const bool isFirstAudio = !probe.hasAudio;
            probe.hasAudio = true;
            if (isFirstAudio) {
                probe.audioCodec = currentCodecName;
                probe.sampleRate = currentSampleRate;
                probe.channels = currentChannels;
                probe.bitRate = currentBitRate;
                probe.sampleFmt = currentSampleFmt;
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
        currentSampleRate = 0;
        currentChannels = 0;
        currentBitRate = 0;
        currentSampleFmt.clear();
        currentAttachedPic = false;
    };

    while (std::getline(iss, line)) {
        line = trim(line);
        if (line == "[STREAM]") {
            section = Section::Stream;
            continue;
        }
        if (line == "[/STREAM]") {
            flushStream();
            section = Section::None;
            continue;
        }
        if (line == "[FORMAT]") {
            section = Section::Format;
            continue;
        }
        if (line == "[/FORMAT]") {
            section = Section::None;
            continue;
        }
        const size_t eq = line.find('=');
        if (eq == std::string::npos) {
            continue;
        }
        const std::string key = line.substr(0, eq);
        const std::string val = line.substr(eq + 1);
        if (section == Section::Stream) {
            if (key == "codec_name") {
                currentCodecName = val;
            } else if (key == "codec_type") {
                currentCodecType = val;
            } else if (key == "sample_rate" && val != "N/A" && !val.empty()) {
                try {
                    currentSampleRate = std::stoi(val);
                } catch (...) {
                }
            } else if (key == "channels" && val != "N/A" && !val.empty()) {
                try {
                    currentChannels = std::stoi(val);
                } catch (...) {
                }
            } else if (key == "bit_rate" && val != "N/A" && !val.empty()) {
                try {
                    currentBitRate = std::stoll(val);
                } catch (...) {
                }
            } else if (key == "sample_fmt" && val != "N/A") {
                currentSampleFmt = val;
            } else if (key == "DISPOSITION:attached_pic") {
                currentAttachedPic = (val == "1");
            } else if (key.rfind("TAG:", 0) == 0) {
                probe.existingTags.emplace_back(key.substr(4), val);
            }
        } else if (section == Section::Format) {
            if (key == "duration" && val != "N/A" && !val.empty()) {
                try {
                    probe.duration = std::stod(val);
                } catch (...) {
                }
            } else if (key == "bit_rate" && val != "N/A" && !val.empty()) {
                try {
                    formatBitRate = std::stoll(val);
                } catch (...) {
                }
            } else if (key.rfind("TAG:", 0) == 0) {
                probe.existingTags.emplace_back(key.substr(4), val);
            }
        }
    }
    if (section == Section::Stream) {
        flushStream();
    }
    if (probe.bitRate <= 0 && formatBitRate > 0) {
        probe.bitRate = formatBitRate;
    }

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
    bool invert,
    bool preserveGaps,
    const std::string& audioCodec,
    bool includeChapters) {
    ExportPlan plan;
    const std::string codecLower = toLower(audioCodec);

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
        if (includeChapters && !audibleWaves.empty()) {
            resolved = ExportMode::Clips;
        } else if (firstLabels != nullptr && (audibleWaves.empty() || !hasClipEdits(*audibleWaves[0]))) {
            resolved = ExportMode::Labels;
        } else if (!audibleWaves.empty()) {
            resolved = ExportMode::Clips;
            if (firstLabels != nullptr) {
                plan.warnings.push_back(
                    "Project has both edited clips and labels; exporting clips. "
                    "Use 'Remove Labeled Regions' to cut by labels, or 'Embed Labels as Chapters' "
                    "to write labels as chapter markers.");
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
        plan.trackGain = track.gain;

        if (!snapshot.masterActiveEffects.empty()) {
            plan.warnings.push_back(
                "Active master realtime effects will be ignored during stream copy.");
        }
        if (!track.activeEffects.empty()) {
            plan.warnings.push_back(
                "Active track realtime effects will be ignored during stream copy.");
        }
        if (std::abs(track.gain - 1.0) > 1e-4) {
            const double gainDb = linearGainToDb(track.gain);
            if (codecLower.empty()) {
                plan.warnings.push_back(
                    "Track gain is not 1.0; volume changes are ignored during stream copy.");
            } else if (codecLower != "opus" && codecLower != "mp3") {
                std::ostringstream oss;
                oss << std::fixed << std::setprecision(2)
                    << "Track gain (" << (gainDb >= 0.0 ? "+" : "") << gainDb
                    << " dB) will be written as a REPLAYGAIN_TRACK_GAIN metadata tag "
                       "(players without ReplayGain enabled, such as browsers, may ignore it).";
                plan.warnings.push_back(oss.str());
            }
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

        std::optional<double> prevPlayEnd;
        for (size_t i = 0; i < sortedClips.size(); ++i) {
            const auto& clip = sortedClips[i];
            if (clip.centShift != 0 || std::abs(clip.stretchRatio - 1.0) > 1e-4) {
                plan.warnings.push_back(
                    "Clip '" + clip.name + "' has pitch/speed changes; ignored during stream copy.");
            }
            if (clip.hasNonUnityEnvelope) {
                if (codecLower == "mp3" && !invert) {
                    plan.hasEnvelopeGain = true;
                } else {
                    plan.warnings.push_back(
                        "Clip '" + clip.name + "' has envelope points; envelopes are only applied "
                        "losslessly for MP3 (1.5 dB steps) and are ignored for other codecs.");
                }
            }
            if (mediaDuration.has_value() && clip.sequenceDuration() > 0.0) {
                const double diff = std::abs(clip.sequenceDuration() - *mediaDuration);
                if (diff > kDurationMismatchToleranceSec) {
                    plan.hasDestructiveEditWarning = true;
                    std::ostringstream oss;
                    oss << std::fixed << std::setprecision(2)
                        << "Clip '" << clip.name << "' sequence duration (" << clip.sequenceDuration()
                        << "s) differs from original media duration (" << *mediaDuration
                        << "s). Ordinary destructive Delete/Cut (Delete/Backspace/Ctrl+K) inside a "
                           "clip erases source timestamp mapping, so stream copy may export the "
                           "wrong range (e.g. starting from 0:00). Undo and use "
                           "Edit > Remove Special > Delete and leave gap (Ctrl+Alt+K), drag clip "
                           "edges inward, or use Labels (Ctrl+B) + Remove Labeled Regions.";
                    plan.warnings.push_back(oss.str());
                }
            }

            const double start = clip.sourceStart();
            double end = clip.sourceEnd();
            if (mediaDuration.has_value()) {
                end = std::min(end, *mediaDuration);
            }
            if (end - start > kMinSegmentSec) {
                if (prevPlayEnd.has_value()) {
                    const double gap = clip.playStart() - *prevPlayEnd;
                    if (gap > kGapThresholdSec && !invert) {
                        if (preserveGaps) {
                            Segment silenceSeg;
                            silenceSeg.start = 0.0;
                            silenceSeg.end = gap;
                            silenceSeg.label = "silence";
                            silenceSeg.isSilence = true;
                            silenceSeg.timelineStart = *prevPlayEnd;
                            plan.segments.push_back(std::move(silenceSeg));
                        } else {
                            plan.collapsedGaps = true;
                        }
                    } else if (gap < -0.05) {
                        plan.warnings.push_back("Clips overlap on the timeline.");
                    }
                }
                Segment seg;
                seg.start = start;
                seg.end = end;
                seg.label = clip.name;
                seg.isSilence = false;
                seg.timelineStart = clip.playStart();
                if (clip.hasNonUnityEnvelope) {
                    seg.envelopePoints = clip.envelopePoints;
                    seg.envelopeDefault = clip.envelopeDefault;
                    seg.envelopeOrigin = start;
                }
                plan.segments.push_back(std::move(seg));
                prevPlayEnd = clip.playEnd();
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
                plan.segments.push_back(makeSegment(0.0, std::min(labels[0].start, *mediaDuration)));
            }
            for (size_t i = 0; i < labels.size(); ++i) {
                const double s = std::clamp(labels[i].start, 0.0, *mediaDuration);
                const double nextS = (i + 1 < labels.size()) ? labels[i + 1].start : *mediaDuration;
                const double e = std::clamp(nextS, s, *mediaDuration);
                if (e - s > kMinSegmentSec) {
                    plan.segments.push_back(makeSegment(s, e, labels[i].title));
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
                    plan.segments.push_back(makeSegment(s, e, lbl.title));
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
        return plan;
    }

    if (includeChapters) {
        if (firstLabels == nullptr) {
            plan.error = "Project contains no non-empty label track for chapters.";
            return plan;
        }
        if (nonEmptyLabelTracks > 1) {
            plan.warnings.push_back(
                "Multiple label tracks found; embedding chapters from '" + firstLabels->name + "'.");
        }
        plan.chapters = buildChaptersFromLabels(*firstLabels, plan.segments, plan.totalDuration());
        if (plan.chapters.empty()) {
            plan.warnings.push_back(
                "Label track '" + firstLabels->name + "' has no labels overlapping the exported "
                "timeline; no chapters will be embedded.");
        }
    }
    return plan;
}

double linearGainToDb(double gain) {
    if (gain <= 1e-5) {
        return -96.0;
    }
    return 20.0 * std::log10(gain);
}

double evaluateEnvelopeGain(
    const std::vector<std::pair<double, double>>& points,
    double t,
    double defaultVal) {
    if (points.empty()) {
        return defaultVal;
    }
    if (t <= points.front().first) {
        return points.front().second;
    }
    if (t >= points.back().first) {
        return points.back().second;
    }

    size_t lo = 0;
    size_t hi = points.size() - 1;
    while (lo + 1 < hi) {
        const size_t mid = (lo + hi) / 2;
        if (points[mid].first <= t) {
            lo = mid;
        } else {
            hi = mid;
        }
    }

    const double t0 = points[lo].first;
    const double v0 = points[lo].second;
    const double t1 = points[hi].first;
    const double v1 = points[hi].second;
    const double span = t1 - t0;
    if (span <= 1e-12) {
        return v1;
    }
    const double frac = (t - t0) / span;
    if (v0 > 0.0 && v1 > 0.0) {
        return v0 * std::pow(v1 / v0, frac);
    }
    return v0 + (v1 - v0) * frac;
}

double parseReplayGainDb(const std::vector<std::pair<std::string, std::string>>& tags) {
    for (const auto& [k, v] : tags) {
        if (toUpper(trim(k)) == "REPLAYGAIN_TRACK_GAIN") {
            try {
                size_t idx = 0;
                const double parsed = std::stod(trim(v), &idx);
                if (idx > 0 && std::isfinite(parsed)) {
                    return parsed;
                }
            } catch (...) {
            }
        }
    }
    return 0.0;
}

namespace {

uint32_t oggCrc32(const uint8_t* data, size_t len) {
    static uint32_t table[256] = {};
    static bool initialized = false;
    if (!initialized) {
        for (uint32_t i = 0; i < 256; ++i) {
            uint32_t r = i << 24;
            for (int b = 0; b < 8; ++b) {
                r = (r & 0x80000000U) ? ((r << 1) ^ 0x04C11DB7U) : (r << 1);
            }
            table[i] = r;
        }
        initialized = true;
    }
    uint32_t crc = 0;
    for (size_t i = 0; i < len; ++i) {
        crc = (crc << 8) ^ table[((crc >> 24) ^ data[i]) & 0xFFU];
    }
    return crc;
}

uint32_t readBitsBe(const std::vector<uint8_t>& buf, size_t bitOffset, int width) {
    uint32_t val = 0;
    for (int i = 0; i < width; ++i) {
        const size_t pos = bitOffset + static_cast<size_t>(i);
        const uint8_t bit = (buf[pos >> 3] >> (7 - (pos & 7))) & 1U;
        val = (val << 1) | bit;
    }
    return val;
}

void writeBitsBe(std::vector<uint8_t>& buf, size_t bitOffset, int width, uint32_t value) {
    for (int i = 0; i < width; ++i) {
        const size_t pos = bitOffset + static_cast<size_t>(i);
        const int shift = 7 - static_cast<int>(pos & 7);
        const uint8_t bit = static_cast<uint8_t>((value >> (width - 1 - i)) & 1U);
        if (bit) {
            buf[pos >> 3] |= static_cast<uint8_t>(1U << shift);
        } else {
            buf[pos >> 3] &= static_cast<uint8_t>(~(1U << shift));
        }
    }
}

uint16_t mp3Crc16(const uint8_t* hdrTail, const uint8_t* sideInfo, size_t sideLen) {
    uint16_t crc = 0xFFFF;
    auto update = [&](const uint8_t* p, size_t n) {
        for (size_t i = 0; i < n; ++i) {
            crc ^= static_cast<uint16_t>(p[i]) << 8;
            for (int b = 0; b < 8; ++b) {
                crc = (crc & 0x8000U) ? static_cast<uint16_t>((crc << 1) ^ 0x8005U)
                                      : static_cast<uint16_t>(crc << 1);
            }
        }
    };
    update(hdrTail, 2);
    update(sideInfo, sideLen);
    return crc;
}

} // namespace

double applyOpusOutputGain(const std::string& path, double gainDb, std::string* errorOut) {
    const int deltaQ78 = static_cast<int>(std::llround(gainDb * 256.0));
    if (deltaQ78 == 0) {
        return 0.0;
    }

    std::fstream fsFile(path, std::ios::in | std::ios::out | std::ios::binary);
    if (!fsFile) {
        if (errorOut) {
            *errorOut = "Could not open Ogg Opus file for output_gain patching: " + path;
        }
        return 0.0;
    }

    uint8_t hdr[27] = {};
    fsFile.read(reinterpret_cast<char*>(hdr), 27);
    if (fsFile.gcount() < 27 || std::memcmp(hdr, "OggS", 4) != 0) {
        if (errorOut) {
            *errorOut = "Not a valid Ogg file (missing OggS magic): " + path;
        }
        return 0.0;
    }

    const size_t nSegs = hdr[26];
    std::vector<uint8_t> segTable(nSegs);
    if (nSegs > 0) {
        fsFile.read(reinterpret_cast<char*>(segTable.data()), static_cast<std::streamsize>(nSegs));
        if (static_cast<size_t>(fsFile.gcount()) < nSegs) {
            if (errorOut) {
                *errorOut = "Truncated Ogg segment table in " + path;
            }
            return 0.0;
        }
    }

    size_t bodyLen = 0;
    for (uint8_t s : segTable) {
        bodyLen += s;
    }
    std::vector<uint8_t> body(bodyLen);
    if (bodyLen > 0) {
        fsFile.read(reinterpret_cast<char*>(body.data()), static_cast<std::streamsize>(bodyLen));
    }
    if (static_cast<size_t>(fsFile.gcount()) < bodyLen || bodyLen < 19 ||
        std::memcmp(body.data(), "OpusHead", 8) != 0) {
        if (errorOut) {
            *errorOut = "First Ogg page does not contain an OpusHead header: " + path;
        }
        return 0.0;
    }

    std::vector<uint8_t> page;
    page.reserve(27 + nSegs + bodyLen);
    page.insert(page.end(), hdr, hdr + 27);
    page.insert(page.end(), segTable.begin(), segTable.end());
    page.insert(page.end(), body.begin(), body.end());

    const size_t gainOff = 27 + nSegs + 16;
    const uint16_t rawOld =
        static_cast<uint16_t>(page[gainOff]) | (static_cast<uint16_t>(page[gainOff + 1]) << 8);
    const int16_t oldQ78 = static_cast<int16_t>(rawOld);
    const int clamped = std::clamp(static_cast<int>(oldQ78) + deltaQ78, -32768, 32767);
    const int actualDelta = clamped - static_cast<int>(oldQ78);
    if (actualDelta == 0) {
        return 0.0;
    }

    const uint16_t rawNew = static_cast<uint16_t>(static_cast<int16_t>(clamped));
    page[gainOff] = static_cast<uint8_t>(rawNew & 0xFFU);
    page[gainOff + 1] = static_cast<uint8_t>((rawNew >> 8) & 0xFFU);

    page[22] = page[23] = page[24] = page[25] = 0;
    const uint32_t crc = oggCrc32(page.data(), page.size());
    page[22] = static_cast<uint8_t>(crc & 0xFFU);
    page[23] = static_cast<uint8_t>((crc >> 8) & 0xFFU);
    page[24] = static_cast<uint8_t>((crc >> 16) & 0xFFU);
    page[25] = static_cast<uint8_t>((crc >> 24) & 0xFFU);

    fsFile.seekp(0, std::ios::beg);
    fsFile.write(reinterpret_cast<const char*>(page.data()), static_cast<std::streamsize>(page.size()));
    fsFile.flush();
    if (!fsFile) {
        if (errorOut) {
            *errorOut = "Failed writing patched OpusHead page to " + path;
        }
        return 0.0;
    }
    return static_cast<double>(actualDelta) / 256.0;
}

int applyMp3GlobalGain(
    const std::string& path,
    const std::function<double(double)>& gainDbAt,
    std::string* errorOut) {
    std::ifstream ifs(path, std::ios::binary);
    if (!ifs) {
        if (errorOut) {
            *errorOut = "Could not open MP3 file for global_gain patching: " + path;
        }
        return 0;
    }
    std::vector<uint8_t> data(
        (std::istreambuf_iterator<char>(ifs)), std::istreambuf_iterator<char>());
    ifs.close();

    size_t end = data.size();
    if (end >= 128 && std::memcmp(data.data() + end - 128, "TAG", 3) == 0) {
        end -= 128;
    }

    size_t pos = 0;
    while (pos + 10 <= end && std::memcmp(data.data() + pos, "ID3", 3) == 0) {
        const uint8_t flags = data[pos + 5];
        const size_t tagSize = (static_cast<size_t>(data[pos + 6] & 0x7FU) << 21) |
                               (static_cast<size_t>(data[pos + 7] & 0x7FU) << 14) |
                               (static_cast<size_t>(data[pos + 8] & 0x7FU) << 7) |
                               static_cast<size_t>(data[pos + 9] & 0x7FU);
        const size_t footer = (flags & 0x10U) ? 10 : 0;
        pos += 10 + tagSize + footer;
    }

    static constexpr int kBitratesV1[16] = {
        0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0};
    static constexpr int kBitratesV2[16] = {
        0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0};
    static constexpr double kStepDb = 1.505149978319906;

    double audioTime = 0.0;
    int modifiedFrames = 0;
    bool changedAny = false;

    while (pos + 4 <= end) {
        const uint8_t b0 = data[pos];
        const uint8_t b1 = data[pos + 1];
        const uint8_t b2 = data[pos + 2];
        const uint8_t b3 = data[pos + 3];
        if (b0 != 0xFF || (b1 & 0xE0U) != 0xE0U) {
            ++pos;
            continue;
        }
        const int ver = (b1 >> 3) & 0x03;
        const int layer = (b1 >> 1) & 0x03;
        const int brIdx = (b2 >> 4) & 0x0F;
        const int srIdx = (b2 >> 2) & 0x03;
        if (ver == 1 || layer != 1 || brIdx == 0 || brIdx == 15 || srIdx == 3) {
            ++pos;
            continue;
        }

        const int padding = (b2 >> 1) & 0x01;
        const bool hasCrc = (b1 & 0x01U) == 0;
        const int nch = (((b3 >> 6) & 0x03) == 3) ? 1 : 2;
        int sr = 44100;
        if (ver == 3) {
            static constexpr int kSr[3] = {44100, 48000, 32000};
            sr = kSr[srIdx];
        } else if (ver == 2) {
            static constexpr int kSr[3] = {22050, 24000, 16000};
            sr = kSr[srIdx];
        } else {
            static constexpr int kSr[3] = {11025, 12000, 8000};
            sr = kSr[srIdx];
        }

        const int spf = (ver == 3) ? 1152 : 576;
        const int kbps = (ver == 3) ? kBitratesV1[brIdx] : kBitratesV2[brIdx];
        const size_t frameSize =
            static_cast<size_t>(((ver == 3) ? 144 : 72) * kbps * 1000 / sr + padding);
        const size_t sideLen = (ver == 3) ? (nch == 1 ? 17 : 32) : (nch == 1 ? 9 : 17);
        const size_t sideStart = pos + 4 + (hasCrc ? 2 : 0);

        if (frameSize < (sideStart - pos) + sideLen || pos + frameSize > end) {
            ++pos;
            continue;
        }

        const size_t xingPos = sideStart + sideLen;
        const bool isXing =
            (xingPos + 4 <= pos + frameSize &&
             (std::memcmp(data.data() + xingPos, "Xing", 4) == 0 ||
              std::memcmp(data.data() + xingPos, "Info", 4) == 0)) ||
            (pos + 40 <= pos + frameSize && std::memcmp(data.data() + pos + 36, "VBRI", 4) == 0);
        if (isXing) {
            pos += frameSize;
            continue;
        }

        const double frameDur = static_cast<double>(spf) / static_cast<double>(sr);
        const double tMid = audioTime + 0.5 * frameDur;
        const double gainDb = gainDbAt(tMid);
        const int deltaSteps = static_cast<int>(std::llround(gainDb / kStepDb));
        audioTime += frameDur;

        if (deltaSteps != 0) {
            const int nGranules = (ver == 3) ? 2 : 1;
            const size_t granuleBits = (ver == 3) ? 59 : 63;
            const size_t baseBits = (ver == 3) ? (nch == 1 ? 18 : 20) : (nch == 1 ? 9 : 10);

            bool frameChanged = false;
            for (int gr = 0; gr < nGranules; ++gr) {
                for (int ch = 0; ch < nch; ++ch) {
                    const size_t entryBit =
                        sideStart * 8 + baseBits + static_cast<size_t>(gr * nch + ch) * granuleBits;
                    if (readBitsBe(data, entryBit, 12) == 0) {
                        continue;
                    }
                    const size_t gainBit = entryBit + 21;
                    const int oldGain = static_cast<int>(readBitsBe(data, gainBit, 8));
                    const int newGain = std::clamp(oldGain + deltaSteps, 0, 255);
                    if (newGain != oldGain) {
                        writeBitsBe(data, gainBit, 8, static_cast<uint32_t>(newGain));
                        frameChanged = true;
                    }
                }
            }

            if (frameChanged) {
                if (hasCrc) {
                    const uint16_t crc =
                        mp3Crc16(data.data() + pos + 2, data.data() + sideStart, sideLen);
                    data[pos + 4] = static_cast<uint8_t>((crc >> 8) & 0xFFU);
                    data[pos + 5] = static_cast<uint8_t>(crc & 0xFFU);
                }
                ++modifiedFrames;
                changedAny = true;
            }
        }

        pos += frameSize;
    }

    if (changedAny) {
        std::ofstream ofs(path, std::ios::binary | std::ios::trunc);
        ofs.write(reinterpret_cast<const char*>(data.data()), static_cast<std::streamsize>(data.size()));
        ofs.flush();
        if (!ofs && errorOut) {
            *errorOut = "Failed writing patched MP3 global_gain frames to " + path;
        }
    }
    return modifiedFrames;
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

std::string generateSilenceFile(
    const MediaProbe& probe,
    double durationSec,
    const std::string& outputPath,
    const std::string& ffmpegBin) {
    if (durationSec <= 0.0) {
        return "Silence duration must be positive.";
    }
    const std::string codec = toLower(probe.audioCodec);
    const fs::path outPath(outputPath);
    const std::string outExt = toLower(outPath.extension().string());

    if (codec == "mp3") {
        const int sr = probe.sampleRate > 0 ? probe.sampleRate : 44100;
        const int ch = probe.channels > 0 ? probe.channels : 2;
        if (outExt == ".mp3") {
            if (!writeSilentMp3File(outPath, durationSec, sr, ch, probe.bitRate)) {
                return "Failed to write silent MP3 frames to " + outputPath;
            }
            return {};
        }
        const fs::path rawMp3 = outPath.string() + ".raw.mp3";
        if (!writeSilentMp3File(rawMp3, durationSec, sr, ch, probe.bitRate)) {
            return "Failed to write temporary silent MP3 frames.";
        }
        const auto res = runProcess({
            ffmpegBin, "-hide_banner", "-loglevel", "warning", "-y",
            "-i", rawMp3.string(), "-c", "copy", outputPath,
        });
        std::error_code ec;
        fs::remove(rawMp3, ec);
        if (res.exitCode != 0) {
            return "ffmpeg failed remuxing silent MP3 gap: " + trim(res.stderrText);
        }
        return {};
    }

    const int sr = probe.sampleRate > 0 ? probe.sampleRate : (codec == "opus" ? 48000 : 44100);
    const std::string cl = channelLayoutArg(probe.channels);
    const std::string srcExpr = "anullsrc=r=" + std::to_string(sr) + ":cl=" + cl;

    std::vector<std::pair<std::string, bool>> encoders;
    if (codec == "opus") {
        encoders.emplace_back("libopus", false);
        encoders.emplace_back("opus", true);
    } else if (codec == "vorbis") {
        encoders.emplace_back("libvorbis", false);
        encoders.emplace_back("vorbis", true);
    } else if (!codec.empty()) {
        encoders.emplace_back(codec, false);
    } else {
        return "Cannot generate silence: unknown source audio codec.";
    }

    std::string lastErr;
    for (const auto& [enc, needsStrict] : encoders) {
        std::vector<std::string> args = {
            ffmpegBin, "-hide_banner", "-loglevel", "warning", "-y",
            "-f", "lavfi", "-i", srcExpr,
            "-t", formatSecondsFixed(durationSec),
            "-c:a", enc,
        };
        if (needsStrict) {
            args.push_back("-strict");
            args.push_back("-2");
        }
        if (probe.bitRate > 0 && (codec == "aac" || codec == "opus" || codec == "ac3" || codec == "eac3" || codec == "mp2")) {
            args.push_back("-b:a");
            args.push_back(std::to_string(probe.bitRate));
        }
        if (!probe.sampleFmt.empty() && codec == "flac") {
            args.push_back("-sample_fmt");
            args.push_back(probe.sampleFmt);
        }
        args.push_back(outputPath);

        const auto res = runProcess(args);
        if (res.exitCode == 0) {
            return {};
        }
        lastErr = trim(res.stderrText);
    }
    return "ffmpeg silence generation failed for codec '" + codec + "': " + lastErr;
}

std::string exportConcat(
    const MediaProbe& probe,
    const std::vector<Segment>& segments,
    const std::string& outputPath,
    const std::vector<std::pair<std::string, std::string>>& projectTags,
    bool applyProjectTags,
    const std::string& ffmpegBin,
    bool replaceMetadata,
    const std::vector<Chapter>& chapters,
    double gainDb) {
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
    const bool useVorbisChapters = !chapters.empty() && usesVorbisCommentChapters(probe);
    const bool useFfmetaChapters = !chapters.empty() && !useVorbisChapters;
    auto customTags = buildReplayGainTags(probe, gainDb);
    if (useVorbisChapters) {
        const auto chTags = buildVorbisCommentChapterTags(chapters);
        customTags.insert(customTags.end(), chTags.begin(), chTags.end());
    }

    if (segments.size() == 1) {
        if (segments[0].isSilence) {
            return generateSilenceFile(probe, segments[0].duration(), outputPath, ffmpegBin);
        }
        std::string chTmpDir;
        std::string chFileStr;
        struct TempDirGuard {
            std::string dir;
            ~TempDirGuard() {
                if (!dir.empty()) {
                    std::error_code cleanEc;
                    fs::remove_all(dir, cleanEc);
                }
            }
        } chGuard;

        if (useFfmetaChapters) {
            std::string tmpl =
                (fs::temp_directory_path(ec) / "aup_no_reencode_ch_XXXXXX").string();
            std::vector<char> tmplBuf(tmpl.begin(), tmpl.end());
            tmplBuf.push_back('\0');
            char* created = ::mkdtemp(tmplBuf.data());
            if (created == nullptr) {
                return "Failed to create temporary directory for chapters.";
            }
            chTmpDir = created;
            chGuard.dir = chTmpDir;
            const fs::path chPath = fs::path(chTmpDir) / "chapters.ffmeta";
            {
                std::ofstream ofs(chPath);
                ofs << formatFfmetadataChapters(chapters);
            }
            chFileStr = chPath.string();
        }

        const auto args = buildExtractArgs(
            ffmpegBin,
            probe,
            segments[0],
            outputPath,
            extraMeta,
            false,
            replaceMetadata,
            customTags,
            chFileStr);
        const auto res = runProcess(args);
        if (res.exitCode != 0) {
            return "ffmpeg failed: " + trim(res.stderrText);
        }
        return applyPostExportGain(probe, segments, outputPath, gainDb);
    }

    // Create temporary directory for intermediate stream-copied segments (and silence gaps)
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
        name << (segments[i].isSilence ? "gap_" : "seg_")
             << std::setfill('0') << std::setw(4) << (i + 1) << ext;
        const fs::path segFile = tmpDir / name.str();
        if (segments[i].isSilence) {
            const std::string err =
                generateSilenceFile(probe, segments[i].duration(), segFile.string(), ffmpegBin);
            if (!err.empty()) {
                return err;
            }
        } else {
            const auto args =
                buildExtractArgs(ffmpegBin, probe, segments[i], segFile.string(), {}, true, false);
            const auto res = runProcess(args);
            if (res.exitCode != 0) {
                return "ffmpeg segment extract failed: " + trim(res.stderrText);
            }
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
    };
    int nextInputIdx = 1;
    int metaInputIdx = -1;
    if (!replaceMetadata) {
        concatArgs.push_back("-i");
        concatArgs.push_back(probe.path);
        metaInputIdx = nextInputIdx++;
    }
    int chapterInputIdx = -1;
    if (useFfmetaChapters) {
        const fs::path chPath = tmpDir / "chapters.ffmeta";
        {
            std::ofstream ofs(chPath);
            ofs << formatFfmetadataChapters(chapters);
        }
        concatArgs.push_back("-f");
        concatArgs.push_back("ffmetadata");
        concatArgs.push_back("-i");
        concatArgs.push_back(chPath.string());
        chapterInputIdx = nextInputIdx++;
    }

    concatArgs.push_back("-map");
    concatArgs.push_back("0");
    concatArgs.push_back("-map_metadata");
    concatArgs.push_back(replaceMetadata ? "-1" : std::to_string(metaInputIdx));
    if (chapterInputIdx >= 0) {
        concatArgs.push_back("-map_chapters");
        concatArgs.push_back(std::to_string(chapterInputIdx));
    }
    for (const auto& [k, v] : extraMeta) {
        concatArgs.push_back("-metadata");
        concatArgs.push_back(k + "=" + v);
    }
    appendCustomTags(concatArgs, probe, outputPath, customTags);
    concatArgs.push_back("-c");
    concatArgs.push_back("copy");
    concatArgs.push_back(outputPath);

    const auto res = runProcess(concatArgs);
    if (res.exitCode != 0) {
        return "ffmpeg concat failed: " + trim(res.stderrText);
    }
    return applyPostExportGain(probe, segments, outputPath, gainDb);
}

std::pair<std::vector<std::string>, std::string> exportSplit(
    const MediaProbe& probe,
    const std::vector<Segment>& segments,
    const std::string& outputDir,
    const std::vector<std::pair<std::string, std::string>>& projectTags,
    bool applyProjectTags,
    const std::string& ffmpegBin,
    bool replaceMetadata,
    double gainDb) {
    std::vector<std::string> written;
    std::vector<Segment> audioSegments;
    for (const auto& seg : segments) {
        if (!seg.isSilence) {
            audioSegments.push_back(seg);
        }
    }
    if (audioSegments.empty()) {
        return {written, "No segments to export."};
    }

    std::error_code ec;
    const fs::path outDir(outputDir);
    fs::create_directories(outDir, ec);

    const fs::path srcPath(probe.path);
    const std::string ext = srcPath.extension().string();
    const std::string srcStem = srcPath.stem().string();
    const size_t width = std::max<size_t>(2, std::to_string(audioSegments.size()).size());
    const auto baseMeta = applyProjectTags ? mapProjectTags(projectTags)
                                           : std::vector<std::pair<std::string, std::string>>{};
    const auto replayGainTags = buildReplayGainTags(probe, gainDb);

    std::set<std::string> usedLower;
    for (size_t i = 0; i < audioSegments.size(); ++i) {
        const auto& seg = audioSegments[i];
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
            upsertMetadata(segMeta, "title", seg.label);
        }
        upsertMetadata(
            segMeta, "track", std::to_string(i + 1) + "/" + std::to_string(audioSegments.size()));

        const auto args = buildExtractArgs(
            ffmpegBin, probe, seg, outFile.string(), segMeta, false, replaceMetadata, replayGainTags);
        const auto res = runProcess(args);
        if (res.exitCode != 0) {
            return {written, "ffmpeg split failed on " + outFile.string() + ": " + trim(res.stderrText)};
        }
        const std::string gainErr = applyPostExportGain(probe, {seg}, outFile.string(), gainDb);
        if (!gainErr.empty()) {
            return {written, gainErr};
        }
        written.push_back(outFile.string());
    }
    return {written, {}};
}

} // namespace no_reencode
