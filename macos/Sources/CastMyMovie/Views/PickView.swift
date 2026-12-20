import SwiftUI
import UniformTypeIdentifiers

enum MoviePanel {
    static var types: [UTType] {
        var types: [UTType] = [.movie, .video, .mpeg4Movie, .quickTimeMovie, .avi]
        for ext in ["mkv", "webm", "m4v", "ts", "wmv", "flv", "mov", "mpg", "mpeg"] {
            if let t = UTType(filenameExtension: ext) { types.append(t) }
        }
        return types
    }

    @MainActor static func choose(_ completion: (URL) -> Void) {
        let panel = NSOpenPanel()
        panel.title = "Choose a movie"
        panel.message = "Choose the movie to play on your TV."
        panel.allowedContentTypes = types
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.directoryURL = FileManager.default.urls(for: .moviesDirectory, in: .userDomainMask).first
        if panel.runModal() == .OK, let url = panel.url { completion(url) }
    }
}

struct PickView: View {
    let model: AppModel
    @Local private var targeted = false

    private var filtered: [Movie] {
        let q = model.movieFilter.trimmingCharacters(in: .whitespaces)
        guard !q.isEmpty else { return model.movies }
        return model.movies.filter {
            $0.name.localizedCaseInsensitiveContains(q) || $0.folder.localizedCaseInsensitiveContains(q)
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            dropZone
            HStack {
                Text("Movies on this Mac").font(.headline)
                Spacer()
                TextField("Filter", text: Binding(get: { model.movieFilter }, set: { model.movieFilter = $0 }))
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 180)
            }
            list
        }
        .padding(20)
    }

    private var dropZone: some View {
        VStack(spacing: 10) {
            Image(systemName: "film")
                .font(.system(size: 34))
                .foregroundStyle(targeted ? Color.accentColor : Color.secondary)
            Text("Drop a movie here").font(.title3.weight(.medium))
            Button("Choose…") { MoviePanel.choose { model.open(url: $0) } }
                .controlSize(.large)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 26)
        .background(RoundedRectangle(cornerRadius: 14, style: .continuous)
            .fill(targeted ? Color.accentColor.opacity(0.10) : Color.primary.opacity(0.04)))
        .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous)
            .strokeBorder(targeted ? Color.accentColor : Color.primary.opacity(0.25),
                          style: StrokeStyle(lineWidth: 2, dash: [7, 5])))
        .dropDestination(for: URL.self, action: { urls, _ in
            guard let url = urls.first(where: { $0.isFileURL }) else { return false }
            model.open(url: url)
            return true
        }, isTargeted: { targeted = $0 })
    }

    @ViewBuilder private var list: some View {
        if model.moviesLoading && model.movies.isEmpty {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("Looking for movies on this Mac…").foregroundStyle(.secondary)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if let error = model.moviesError, model.movies.isEmpty {
            ErrorBox(message: error)
        } else if filtered.isEmpty {
            Text(model.movies.isEmpty
                 ? "No movies found in Downloads, Movies, Desktop or Documents. Drop one above."
                 : "No movie matches “\(model.movieFilter)”.")
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            ScrollView {
                LazyVStack(spacing: 2) {
                    ForEach(filtered) { movie in
                        MovieRow(movie: movie) { model.scanMovie(path: movie.path) }
                    }
                }
            }
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(Color(nsColor: .controlBackgroundColor)))
            .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).strokeBorder(Color.primary.opacity(0.08)))
        }
    }
}

struct MovieRow: View {
    let movie: Movie
    let action: () -> Void
    @Local private var hovering = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 10) {
                Image(systemName: "film").foregroundStyle(.secondary).frame(width: 20)
                VStack(alignment: .leading, spacing: 1) {
                    Text(movie.name).lineLimit(1).truncationMode(.middle)
                    Text("\(movie.sizeText)  ·  \(movie.folder)")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
                Spacer(minLength: 8)
                if movie.converted { Badge(text: "✓ converted", color: Palette.good) }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .contentShape(Rectangle())
            .background(RoundedRectangle(cornerRadius: 7, style: .continuous)
                .fill(hovering ? Color.accentColor.opacity(0.12) : Color.clear))
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .padding(.horizontal, 4)
    }
}
