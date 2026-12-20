import Foundation

enum UpdateChecker {
    static let latestURL = URL(string: "https://api.github.com/repos/romainhedouin/castmymovie/releases/latest")!

    /// nil when running unbundled (a development build has no version).
    static var currentVersion: String? {
        Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String
    }

    private struct Release: Decodable {
        var tagName: String
        var htmlUrl: String
    }

    /// The latest release when it is newer than this app, else nil. Throws on network or format errors.
    static func newerRelease() async throws -> UpdateNotice? {
        guard let current = currentVersion else { return nil }
        var request = URLRequest(url: latestURL, timeoutInterval: 10)
        request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        request.setValue("CastMyMovie/\(current)", forHTTPHeaderField: "User-Agent")
        let (data, response) = try await URLSession.shared.data(for: request)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw URLError(.badServerResponse) }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let release = try decoder.decode(Release.self, from: data)
        guard let url = URL(string: release.htmlUrl) else { throw URLError(.badURL) }
        let version = Version.stripped(release.tagName)
        return Version.isNewer(version, than: current) ? UpdateNotice(version: version, url: url) : nil
    }
}
