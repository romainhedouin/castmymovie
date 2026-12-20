import Foundation

enum Format {
    /// 3725 -> "1:02:05", 745 -> "12:25" (what the terminal wizard's `fmt_dur` prints).
    static func duration(_ seconds: Double) -> String {
        let total = seconds.isFinite ? Int(max(0, seconds)) : 0
        let h = total / 3600, m = (total % 3600) / 60, s = total % 60
        return h > 0 ? String(format: "%d:%02d:%02d", h, m, s) : String(format: "%02d:%02d", m, s)
    }

    static func speed(_ x: Double?) -> String? {
        guard let x, x.isFinite, x > 0 else { return nil }
        return String(format: "%.1f×", x)
    }

    static func timeLeft(_ eta: Double?) -> String? {
        guard let eta, eta.isFinite, eta >= 0 else { return nil }
        if eta < 90 { return "\(Int(eta.rounded())) s left" }
        if eta < 5400 { return "\(Int((eta / 60).rounded())) min left" }
        return String(format: "%.1f h left", eta / 3600)
    }

    static func mbps(_ x: Double?) -> String {
        guard let x, x.isFinite else { return "?" }
        return String(format: "%.1f", x)
    }

    static func size(_ bytes: Double) -> String {
        bytes >= 1e9 ? String(format: "%.2f GB", bytes / 1e9) : String(format: "%.0f MB", bytes / 1e6)
    }
}

/// The wizard's "Start at" grammar (`cast.parse_time`): `90`, `45:10`, `1:12:30`; blank is the beginning.
enum StartTime {
    enum Result: Equatable {
        case ok(Double)
        case invalid
        case pastEnd
    }

    static func parse(_ text: String) -> Double? {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return 0 }
        let parts = trimmed.split(separator: ":", omittingEmptySubsequences: false)
        guard parts.count <= 3 else { return nil }
        var secs = 0.0
        for part in parts {
            // Python's `str.isdecimal()` then `int()`: any script's decimal digits, no signs, no dots, no `²`.
            let p = part.trimmingCharacters(in: .whitespacesAndNewlines)
            var n = 0.0
            for scalar in p.unicodeScalars {
                guard scalar.properties.numericType == .decimal, let digit = scalar.properties.numericValue else { return nil }
                n = n * 10 + digit
            }
            guard !p.isEmpty else { return nil }
            secs = secs * 60 + n
        }
        return secs
    }

    /// Like `Wizard.ask_start`: invalid text is rejected, and so is a time at or past the end of the movie.
    static func validate(_ text: String, duration: Double) -> Result {
        guard let secs = parse(text) else { return .invalid }
        if duration > 0 && secs >= duration { return .pastEnd }
        return .ok(secs)
    }
}

/// Dotted version numbers: "0.10.1" > "0.9". A leading "v" and trailing text ("-rc1") are ignored.
enum Version {
    static func parts(_ text: String) -> [Int] {
        var s = text.trimmingCharacters(in: .whitespaces)
        if s.hasPrefix("v") || s.hasPrefix("V") { s.removeFirst() }
        return s.split(separator: ".").map { piece in Int(piece.prefix { $0.isNumber }) ?? 0 }
    }

    static func isNewer(_ candidate: String, than current: String) -> Bool {
        let a = parts(candidate), b = parts(current)
        for i in 0..<max(a.count, b.count) {
            let x = i < a.count ? a[i] : 0, y = i < b.count ? b[i] : 0
            if x != y { return x > y }
        }
        return false
    }

    static func stripped(_ tag: String) -> String {
        tag.hasPrefix("v") || tag.hasPrefix("V") ? String(tag.dropFirst()) : tag
    }
}
