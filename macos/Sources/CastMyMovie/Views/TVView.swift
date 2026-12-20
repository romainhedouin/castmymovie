import SwiftUI

struct TVView: View {
    let model: AppModel
    @Local private var showingIP = false

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                if let outcome = model.outcome {
                    Text(outcome.name).font(.headline).lineLimit(1).truncationMode(.middle)
                }
                if model.castStarting {
                    startingCard
                } else {
                    chooser
                }
            }
            .padding(20)
        }
        .task { if model.isLive && model.receivers.isEmpty && !model.discovering { model.discover() } }
        .sheet(isPresented: $showingIP) { IPSheet(model: model, isPresented: $showingIP) }
    }

    // MARK: choosing

    private var chooser: some View {
        VStack(alignment: .leading, spacing: 18) {
            FormSection(title: "Which TV?") { tvList }
            HStack {
                Button("Search again") { model.searchAgain() }.disabled(model.discovering)
                Button("Enter an IP address…") { showingIP = true }
            }
            FormSection(title: "Start at") {
                HStack(spacing: 10) {
                    TextField("Beginning", text: Binding(get: { model.startText }, set: { model.startText = $0 }))
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 140)
                        .onSubmit { model.startCast() }
                    Text("e.g. 90, 45:10 or 1:12:30").font(.callout).foregroundStyle(.secondary)
                }
                startMessage
            }
            if let error = model.castError {
                ErrorBox(message: error, hint: "Make sure the TV is awake and on the same Wi-Fi as this Mac.")
            }
            HStack {
                Button("Back") { model.screen = .ready }
                    .controlSize(.large)
                    .keyboardShortcut(.cancelAction)
                Spacer()
                Button("Play") { model.startCast() }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    .keyboardShortcut(.defaultAction)
                    .disabled(!model.canStartCast)
            }
        }
    }

    @ViewBuilder private var startMessage: some View {
        switch model.startValidation {
        case .ok: EmptyView()
        case .invalid:
            Text("Use minutes:seconds or hours:minutes:seconds, for example 1:12:30")
                .font(.callout).foregroundStyle(Palette.warn)
        case .pastEnd:
            Text("That is past the end of the movie (\(Format.duration(model.movieDuration))).")
                .font(.callout).foregroundStyle(Palette.warn)
        }
    }

    @ViewBuilder private var tvList: some View {
        VStack(alignment: .leading, spacing: 0) {
            if model.discovering {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Looking for Cast devices on your Wi-Fi…").foregroundStyle(.secondary)
                }
                .padding(14)
            } else if let error = model.discoverError {
                Text(error).foregroundStyle(Palette.warn).padding(14)
            } else if model.receivers.isEmpty {
                Text("No Cast devices found. Check that the TV is on and on the same Wi-Fi as this Mac.")
                    .foregroundStyle(.secondary)
                    .padding(14)
            }
            ForEach(Array(model.receivers.enumerated()), id: \.element.id) { index, tv in
                if index > 0 || model.discovering || model.discoverError != nil { Divider() }
                RadioRow(selected: model.selectedReceiverID == tv.id, action: { model.selectedReceiverID = tv.id }) {
                    HStack {
                        Text(tv.name).fontWeight(.medium)
                        Spacer(minLength: 8)
                        Text([tv.model, tv.host].compactMap { $0 }.joined(separator: " · "))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 10)
            }
        }
        .card(padding: 0)
    }

    // MARK: starting

    private var startingCard: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                ProgressView().controlSize(.regular)
                Text("Starting on \(model.selectedReceiver?.name ?? "the TV")…").font(.title3.weight(.medium))
            }
            Text("If macOS asks whether CastMyMovie may find devices on your local network, or whether Python may accept "
                 + "incoming connections, choose Allow: the TV downloads the movie from this Mac.")
                .font(.callout)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                Spacer()
                Button("Cancel") { model.cancelCastStart() }
                    .controlSize(.large)
                    .keyboardShortcut(.cancelAction)
            }
        }
        .card(padding: 16)
    }
}

struct IPSheet: View {
    let model: AppModel
    @Binding var isPresented: Bool
    @Local private var ip = ""
    @Local private var error: String?
    @Local private var busy = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("IP address of the TV").font(.headline)
            Text("Your router lists it, for example 192.168.1.20.").foregroundStyle(.secondary)
            TextField("192.168.1.20", text: $ip)
                .textFieldStyle(.roundedBorder)
                .onSubmit { add() }
            if let error {
                Text(error).font(.callout).foregroundStyle(Palette.warn).fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                Spacer()
                Button("Cancel") { isPresented = false }.keyboardShortcut(.cancelAction)
                Button("Add") { add() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(busy || ip.trimmingCharacters(in: .whitespaces).isEmpty)
            }
        }
        .padding(20)
        .frame(width: 360)
    }

    private func add() {
        let typed = ip.trimmingCharacters(in: .whitespaces)
        guard !typed.isEmpty, !busy else { return }
        busy = true
        error = nil
        Task {
            let problem = await model.addReceiver(ip: typed)
            busy = false
            if let problem { error = problem } else { isPresented = false }
        }
    }
}
