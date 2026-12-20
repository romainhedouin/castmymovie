import Foundation

/// `--smoke-test`: start the backend, wait for `ready`, say `hello`, print its reply, quit. No window, no user folders.
@MainActor
enum SmokeTest {
    static func run() -> Never {
        Task { @MainActor in
            exit(await execute())
        }
        dispatchMain()
    }

    private static func fail(_ message: String, log: URL?) -> Int32 {
        FileHandle.standardError.write(Data("smoke test failed: \(message)\n".utf8))
        if let log, let text = try? String(contentsOf: log, encoding: .utf8), !text.isEmpty {
            FileHandle.standardError.write(Data("--- backend log ---\n\(text.suffix(4000))\n".utf8))
        }
        return 1
    }

    private static func execute() async -> Int32 {
        signal(SIGPIPE, SIG_IGN)
        let log = FileManager.default.temporaryDirectory
            .appendingPathComponent("castmymovie-smoke-\(ProcessInfo.processInfo.processIdentifier).log")
        defer { try? FileManager.default.removeItem(at: log) }

        let backend = Backend(logURL: log)
        var ready: ReadyInfo?
        var exited = false
        backend.onEvent = { if case .ready(let info) = $0 { ready = info } }
        backend.onExit = { _ in exited = true }
        do {
            try backend.start()
        } catch {
            return fail((error as? BackendError)?.message ?? error.localizedDescription, log: nil)
        }

        var waited = 0.0
        while ready == nil && !exited && waited < 20 {
            try? await Task.sleep(nanoseconds: 50_000_000)
            waited += 0.05
        }
        guard ready != nil else {
            await backend.shutdown(timeout: 0.5)
            return fail(exited ? "the backend exited before it was ready" : "no `ready` within 20 s", log: log)
        }

        do {
            let result = try await withTimeout(seconds: 20) { try await backend.request("hello", [:]) }
            guard let object = try? JSONSerialization.jsonObject(with: result, options: .fragmentsAllowed),
                  let line = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]) else {
                await backend.shutdown()
                return fail("`hello` did not return JSON", log: log)
            }
            print(String(decoding: line, as: UTF8.self))
            fflush(stdout)
        } catch {
            await backend.shutdown(timeout: 0.5)
            return fail("`hello`: \((error as? BackendError)?.message ?? error.localizedDescription)", log: log)
        }
        await backend.shutdown()
        return 0
    }

    private static func withTimeout<T: Sendable>(seconds: Double, _ body: @escaping @MainActor () async throws -> T) async throws -> T {
        try await withThrowingTaskGroup(of: T.self) { group in
            group.addTask { try await body() }
            group.addTask {
                try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
                throw BackendError(code: "timeout", message: "no reply within \(Int(seconds)) s")
            }
            defer { group.cancelAll() }
            return try await group.next()!
        }
    }
}
