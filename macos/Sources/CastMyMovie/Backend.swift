import Foundation

/// What the model needs from the Python backend. A protocol so that the model can be built without one (snapshots).
@MainActor
protocol BackendClient: AnyObject {
    /// Sends one request and returns the reply's `result` as JSON data. Throws `BackendError` for error replies.
    func request(_ cmd: String, _ args: [String: Any]) async throws -> Data
}

extension BackendClient {
    func call<T: Decodable>(_ cmd: String, _ args: [String: Any] = [:], as type: T.Type = T.self) async throws -> T {
        let data = try await request(cmd, args)
        do {
            return try Wire.decoder.decode(T.self, from: data)
        } catch {
            throw BackendError(code: "internal", message: "The backend sent a reply the app does not understand (\(cmd)).")
        }
    }

    /// For commands whose result is not used.
    func run(_ cmd: String, _ args: [String: Any] = [:]) async throws {
        _ = try await request(cmd, args)
    }
}

enum BackendPaths {
    static let home = FileManager.default.homeDirectoryForCurrentUser

    static var logDirectory: URL { home.appendingPathComponent("Library/Logs/CastMyMovie", isDirectory: true) }
    static var logFile: URL { logDirectory.appendingPathComponent("backend.log") }

    /// The Python to run: the bundled one, `$CASTMYMOVIE_PYTHON`, then the terminal install's virtualenv.
    static func interpreter(environment env: [String: String] = ProcessInfo.processInfo.environment) -> URL? {
        let fm = FileManager.default
        var candidates: [URL] = []
        if let res = Bundle.main.resourceURL {
            candidates.append(res.appendingPathComponent("python/bin/python3"))
        }
        if let custom = env["CASTMYMOVIE_PYTHON"], !custom.isEmpty {
            candidates.append(URL(fileURLWithPath: (custom as NSString).expandingTildeInPath))
        }
        candidates.append(home.appendingPathComponent(".local/share/castmymovie/venv/bin/python3"))
        return candidates.first { fm.isExecutableFile(atPath: $0.path) }
    }

    static func environment(inherited: [String: String] = ProcessInfo.processInfo.environment) -> [String: String] {
        var env = inherited
        var path: [String] = []
        if let res = Bundle.main.resourceURL {
            let bin = res.appendingPathComponent("bin").path
            if FileManager.default.fileExists(atPath: bin) { path.append(bin) }
        }
        path += ["/opt/homebrew/bin", "/usr/local/bin"]
        if let old = inherited["PATH"], !old.isEmpty { path.append(old) }
        env["PATH"] = path.joined(separator: ":")
        if let src = inherited["CASTMYMOVIE_SRC"], !src.isEmpty {
            env["PYTHONPATH"] = (src as NSString).expandingTildeInPath
        } else {
            env.removeValue(forKey: "PYTHONPATH")
        }
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONNOUSERSITE"] = "1"
        return env
    }

    /// Opens `backend.log` for the new run, keeping the previous one as `backend.1.log`.
    static func openLog(at file: URL) -> FileHandle? {
        let fm = FileManager.default
        try? fm.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
        let previous = file.deletingLastPathComponent().appendingPathComponent("backend.1.log")
        if fm.fileExists(atPath: file.path) {
            try? fm.removeItem(at: previous)
            try? fm.moveItem(at: file, to: previous)
        }
        guard fm.createFile(atPath: file.path, contents: nil) else { return nil }
        return try? FileHandle(forWritingTo: file)
    }
}

/// `python -m castmymovie.service` as a child process, spoken to in JSON lines (docs/gui-protocol.md).
@MainActor
final class Backend: BackendClient {
    var onEvent: ((BackendEvent) -> Void)?
    /// Called once when the process is gone without the app having asked it to quit.
    var onExit: ((Int32) -> Void)?

    let logURL: URL
    private let process = Process()
    private var stdin: FileHandle?
    private var log: FileHandle?
    private var nextID = 1
    private var pending: [Int: CheckedContinuation<Data, Error>] = [:]
    private(set) var isRunning = false
    private var quitting = false

    init(logURL: URL = BackendPaths.logFile) {
        self.logURL = logURL
    }

    func start() throws {
        guard let python = BackendPaths.interpreter() else {
            throw BackendError(code: BackendError.startFailed,
                               message: "castmymovie could not find its Python. Reinstall the app, or set "
                                      + "CASTMYMOVIE_PYTHON when running from a checkout.")
        }
        let inPipe = Pipe(), outPipe = Pipe()
        process.executableURL = python
        process.arguments = ["-m", "castmymovie.service"]
        process.environment = BackendPaths.environment()
        process.currentDirectoryURL = BackendPaths.home
        process.standardInput = inPipe
        process.standardOutput = outPipe
        log = BackendPaths.openLog(at: logURL)
        process.standardError = log ?? FileHandle.nullDevice
        do {
            try process.run()
        } catch {
            throw BackendError(code: BackendError.startFailed,
                               message: "castmymovie could not start its backend: \(error.localizedDescription)")
        }
        isRunning = true
        stdin = inPipe.fileHandleForWriting
        read(from: outPipe.fileHandleForReading)
    }

    private enum Chunk: Sendable {
        case line(Data)
        case exit(Int32)
    }

    /// Reads the backend's stdout on a background queue and feeds each line, in order, to the main actor through a
    /// stream (so no line is lost or reordered, whatever the chunking).
    private func read(from handle: FileHandle) {
        let (stream, continuation) = AsyncStream.makeStream(of: Chunk.self)
        let process = self.process
        DispatchQueue(label: "castmymovie.backend.stdout").async {
            Backend.pump(handle: handle, process: process, into: continuation)
        }
        Task { @MainActor [weak self] in
            for await chunk in stream {
                guard let self else { return }
                switch chunk {
                case .line(let line): self.handle(line: line)
                case .exit(let status): self.processEnded(status: status)
                }
            }
        }
    }

    private nonisolated static func pump(handle: FileHandle, process: Process, into out: AsyncStream<Chunk>.Continuation) {
        var splitter = LineSplitter()
        while true {
            let chunk = handle.availableData
            if chunk.isEmpty { break }
            for line in splitter.feed(chunk) { out.yield(.line(line)) }
        }
        if let rest = splitter.finish() { out.yield(.line(rest)) }
        process.waitUntilExit()
        out.yield(.exit(process.terminationStatus))
        out.finish()
    }

    func handle(line: Data) {
        switch Wire.parse(line) {
        case .reply(let id, let result):
            guard let waiter = pending.removeValue(forKey: id) else { return }
            switch result {
            case .success(let data): waiter.resume(returning: data)
            case .failure(let error): waiter.resume(throwing: error)
            }
        case .event(let event):
            onEvent?(event)
        case .invalid:
            break
        }
    }

    private func processEnded(status: Int32) {
        isRunning = false
        failPending(BackendError(code: BackendError.exited, message: "The backend stopped."))
        try? stdin?.close()
        stdin = nil
        try? log?.close()
        log = nil
        if !quitting { onExit?(status) }
    }

    private func failPending(_ error: BackendError) {
        let waiting = pending
        pending = [:]
        for (_, waiter) in waiting { waiter.resume(throwing: error) }
    }

    func request(_ cmd: String, _ args: [String: Any] = [:]) async throws -> Data {
        guard isRunning, let stdin else {
            throw BackendError(code: BackendError.exited, message: "The backend is not running.")
        }
        let id = nextID
        nextID += 1
        var body = args
        body["id"] = id
        body["cmd"] = cmd
        guard var data = try? JSONSerialization.data(withJSONObject: body) else {
            throw BackendError(code: "bad_request", message: "The request could not be encoded.")
        }
        data.append(0x0A)
        return try await withCheckedThrowingContinuation { continuation in
            pending[id] = continuation
            do {
                try stdin.write(contentsOf: data)
            } catch {
                pending.removeValue(forKey: id)
                continuation.resume(throwing: BackendError(code: BackendError.exited,
                                                           message: "The backend is not responding."))
            }
        }
    }

    /// Asks the backend to quit and waits up to `timeout` seconds for it, then terminates it.
    func shutdown(timeout: Double = 3) async {
        guard isRunning else { return }
        quitting = true
        Task { _ = try? await self.request("quit", [:]) }
        var waited = 0.0
        while isRunning && waited < timeout {
            try? await Task.sleep(nanoseconds: 50_000_000)
            waited += 0.05
        }
        if isRunning {
            process.terminate()
            var more = 0.0
            while isRunning && more < 1 {
                try? await Task.sleep(nanoseconds: 50_000_000)
                more += 0.05
            }
        }
    }
}
