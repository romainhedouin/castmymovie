import Foundation

// Types for docs/gui-protocol.md. Decoded with `.convertFromSnakeCase`; fields the document marks as nullable (or that
// a newer backend might leave out) are optional so that a missing key never takes the whole screen down.

struct ReadyInfo: Codable, Equatable {
    var version: String?
    var python: String?
    var ffmpeg: Bool
    var ffmpegPath: String?
    var ffprobePath: String?
}

struct Movie: Codable, Identifiable, Equatable {
    var path: String
    var name: String
    var size: Double
    var sizeText: String
    var folder: String
    var mtime: Double?
    var converted: Bool
    var id: String { path }
}

struct MoviesResult: Codable { var movies: [Movie] }

struct VideoInfo: Codable, Equatable {
    var codec: String?
    var width: Int?
    var height: Int?
    var fps: Double?
    var text: String
}

struct AudioTrack: Codable, Equatable, Identifiable {
    var index: Int
    var label: String
    var lang: String?
    var id: Int { index }
}

struct BitrateInfo: Codable, Equatable {
    var avgMbps: Double?
    var peakMbps: Double?
}

struct SubtitleChoice: Codable, Equatable, Identifiable {
    var id: Int
    var label: String
    var lang: String?
    var kind: String?
    var file: String?
}

struct ScanResult: Codable, Equatable {
    var path: String
    var name: String
    var folder: String?
    var size: Double?
    var sizeText: String
    var duration: Double
    var durationText: String
    var video: VideoInfo
    var audios: [AudioTrack]
    var defaultAudio: Int?
    var bitrate: BitrateInfo?
    var subtitles: [SubtitleChoice]
    var subtitleSummary: String
    var outputPath: String?
    var outputExists: Bool?
}

struct Preset: Codable, Equatable, Identifiable {
    var key: String
    var name: String
    var mbps: Double
    var limitText: String
    var who: String
    var preview: String
    var mode: String?
    var id: String { key }
}

struct OptionsResult: Codable, Equatable {
    var hevcQuestion: Bool
    var presets: [Preset]
}

struct Check: Codable, Equatable, Identifiable {
    var name: String
    var ok: Bool?
    var detail: String
    var id: String { name + "|" + detail }
}

struct Plan: Codable, Equatable {
    var mode: String
    var video: String
    var audio: String
    var changes: Bool
    var steps: [String]
    var preview: String?
}

struct AnalyzeResult: Codable, Equatable {
    var checks: [Check]
    var plan: Plan
    var canStream: Bool
    var outputPath: String?
    var outputExists: Bool?
}

struct Verification: Codable, Equatable {
    var ok: Bool
    var verdict: String?
    var decodeSpeed: Double?
    var problems: [String]
}

struct SubtitleFile: Codable, Equatable, Identifiable {
    var path: String
    var name: String
    var id: String { path }
}

/// What `convert` or `prepare_stream` produced: a file to cast, or a movie converted on the fly.
struct Outcome: Codable, Equatable {
    var kind: String
    var video: String?
    var name: String
    var sizeText: String?
    var seconds: Double
    var secondsText: String?
    var converted: Bool?
    var asIs: Bool?
    var duration: Double
    var durationText: String?
    var verification: Verification?
    var subtitles: [SubtitleFile]
    var subtitleFailed: String?

    var isStream: Bool { kind == "stream" }
}

struct Receiver: Codable, Equatable, Identifiable, Hashable {
    var id: String
    var name: String
    var model: String?
    var host: String
    var port: Int?
    var label: String?
}

struct ReceiversResult: Codable { var receivers: [Receiver] }
struct ReceiverResult: Codable { var receiver: Receiver }

struct ProgressInfo: Codable, Equatable {
    var label: String
    var done: Double?
    var total: Double?
    var fraction: Double?
    var speed: Double?
    var eta: Double?
    var extra: String?
}

struct ProgressEnd: Codable, Equatable {
    var label: String
    var status: String
}

struct BufferInfo: Codable, Equatable {
    var seconds: Double
    var text: String?
    var word: String?
}

struct LinkInfo: Codable, Equatable {
    var text: String
    var verdict: String?
}

struct EncoderInfo: Codable, Equatable {
    var frontier: Double?
    var speed: Double?
    var ahead: Double?
    var slow: Bool?
    var text: String
}

struct PlayerInfo: Codable, Equatable {
    var position: Double
    var length: Double
    var positionText: String?
    var lengthText: String?
    var state: String
    var notice: String?
    var buffer: BufferInfo?
    var link: LinkInfo?
    var encoder: EncoderInfo?
    var measuring: Bool?
}

struct CastEnded: Codable, Equatable {
    var failed: Bool
    var stoppedByUser: Bool
    var message: String?
}

enum BackendEvent {
    case ready(ReadyInfo)
    case progress(ProgressInfo)
    case progressEnd(ProgressEnd)
    case player(PlayerInfo)
    case castEnded(CastEnded)
    case unknown(String)
}

/// An error reply (`ok: false`) or a failure of the backend process itself.
struct BackendError: Error, LocalizedError, Equatable {
    var code: String
    var message: String
    var path: String?

    var errorDescription: String? { message }

    static let exited = "backend_exited"
    static let startFailed = "backend_start_failed"

    var isCancelled: Bool { code == "cancelled" }
}

enum Wire {
    static let decoder: JSONDecoder = {
        let d = JSONDecoder()
        d.keyDecodingStrategy = .convertFromSnakeCase
        return d
    }()

    /// One line from the backend: a reply to a request, an event, or noise.
    enum Line {
        case reply(id: Int, result: Result<Data, BackendError>)
        case event(BackendEvent)
        case invalid
    }

    static func parse(_ line: Data) -> Line {
        guard let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else { return .invalid }
        if let id = obj["id"] as? Int {
            if obj["ok"] as? Bool == true {
                let result = obj["result"] ?? [String: Any]()
                guard let data = try? JSONSerialization.data(withJSONObject: result, options: .fragmentsAllowed) else {
                    return .reply(id: id, result: .failure(BackendError(code: "internal", message: "Unreadable reply.")))
                }
                return .reply(id: id, result: .success(data))
            }
            let err = BackendError(code: obj["code"] as? String ?? "internal",
                                   message: obj["error"] as? String ?? "Something went wrong.",
                                   path: obj["path"] as? String)
            return .reply(id: id, result: .failure(err))
        }
        guard let name = obj["event"] as? String else { return .invalid }
        func decode<T: Decodable>(_ type: T.Type, _ make: (T) -> BackendEvent) -> Line {
            guard let value = try? decoder.decode(type, from: line) else { return .event(.unknown(name)) }
            return .event(make(value))
        }
        switch name {
        case "ready": return decode(ReadyInfo.self) { .ready($0) }
        case "progress": return decode(ProgressInfo.self) { .progress($0) }
        case "progress_end": return decode(ProgressEnd.self) { .progressEnd($0) }
        case "player": return decode(PlayerInfo.self) { .player($0) }
        case "cast_ended": return decode(CastEnded.self) { .castEnded($0) }
        default: return .event(.unknown(name))
        }
    }
}

/// Splits a byte stream into lines, however the chunks fall: partial lines are kept until their newline arrives, and
/// one chunk may carry several lines.
struct LineSplitter {
    private var buffer = Data()

    mutating func feed(_ chunk: Data) -> [Data] {
        buffer.append(chunk)
        var lines: [Data] = []
        while let nl = buffer.firstIndex(of: 0x0A) {
            var line = buffer[buffer.startIndex..<nl]
            if line.last == 0x0D { line = line.dropLast() }
            if !line.isEmpty { lines.append(Data(line)) }
            buffer = Data(buffer[buffer.index(after: nl)...])
        }
        return lines
    }

    /// The unterminated rest at end of stream, if any.
    mutating func finish() -> Data? {
        defer { buffer = Data() }
        return buffer.isEmpty ? nil : buffer
    }
}
