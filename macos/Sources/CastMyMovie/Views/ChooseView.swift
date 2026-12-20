import SwiftUI

struct ChooseView: View {
    let model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    if let scan = model.scan {
                        FactsCard(scan: scan, audio: audioShown(scan))
                        audioSection(scan)
                        subtitleSection(scan)
                    }
                    if model.hevcQuestionShown { hevcSection }
                    qualitySection
                    reportSection
                    if model.analysis?.canStream == true { whenSection }
                }
                .padding(20)
            }
            Divider()
            footer
        }
    }

    private func audioShown(_ scan: ScanResult) -> AudioTrack? {
        let index = model.audioIndex ?? scan.defaultAudio
        return scan.audios.first { $0.index == index } ?? scan.audios.first
    }

    // MARK: questions

    @ViewBuilder private func audioSection(_ scan: ScanResult) -> some View {
        if scan.audios.count >= 2 {
            FormSection(title: "This movie has several audio tracks. Which one?") {
                Picker("Audio track", selection: Binding(
                    get: { model.audioIndex ?? scan.defaultAudio ?? scan.audios[0].index },
                    set: { model.choose(audio: $0) })) {
                    ForEach(scan.audios) { Text($0.label).tag($0.index) }
                }
                .labelsHidden()
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }

    @ViewBuilder private func subtitleSection(_ scan: ScanResult) -> some View {
        if !scan.subtitles.isEmpty {
            FormSection(title: "Show subtitles on the TV?") {
                Picker("Subtitles", selection: Binding(
                    get: { model.subtitleID }, set: { model.choose(subtitle: $0) })) {
                    Text("Off").tag(Int?.none)
                    ForEach(scan.subtitles) { Text($0.label).tag(Int?.some($0.id)) }
                }
                .labelsHidden()
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }

    private var hevcSection: some View {
        FormSection(title: "This movie is HEVC (H.265). Can your TV play HEVC?") {
            VStack(alignment: .leading, spacing: 8) {
                RadioRow(selected: !model.forceH264, action: { model.choose(forceH264: false) }) {
                    Text("Yes, keep HEVC (Google TV, Chromecast with Google TV, Chromecast Ultra)")
                }
                RadioRow(selected: model.forceH264, action: { model.choose(forceH264: true) }) {
                    Text("No, convert to H.264 (older Chromecasts; a slow re-encode)")
                }
            }
        }
    }

    private var qualitySection: some View {
        FormSection(title: "How good is the Wi-Fi to your TV?") {
            VStack(alignment: .leading, spacing: 10) {
                if model.presets.isEmpty {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text("Checking what each choice would do…").foregroundStyle(.secondary)
                    }
                }
                ForEach(model.presets) { preset in
                    RadioRow(selected: model.quality == .preset(preset.key),
                             action: { model.choose(quality: .preset(preset.key)) }) {
                        VStack(alignment: .leading, spacing: 2) {
                            HStack {
                                Text(preset.name).fontWeight(.medium)
                                Text(preset.limitText).foregroundStyle(.secondary)
                                Spacer(minLength: 8)
                                Badge(text: preset.preview, color: previewColor(preset.preview))
                            }
                            Text(preset.who).font(.callout).foregroundStyle(.secondary)
                        }
                    }
                }
                RadioRow(selected: model.quality == .custom, action: { model.choose(quality: .custom) }) {
                    HStack(spacing: 8) {
                        Text("Custom…").fontWeight(.medium)
                        TextField("8", text: Binding(get: { model.customText }, set: { model.set(customText: $0) }))
                            .textFieldStyle(.roundedBorder)
                            .multilineTextAlignment(.trailing)
                            .frame(width: 64)
                        Text("Mbit/s").foregroundStyle(.secondary)
                        if model.quality == .custom && model.customMbps == nil {
                            Text("Enter a number such as 8 or 12.5").font(.callout).foregroundStyle(Palette.warn)
                        }
                        Spacer(minLength: 0)
                    }
                }
            }
        }
    }

    private func previewColor(_ text: String) -> Color {
        text.contains("slow") ? Palette.warn : text.contains("as is") ? Palette.good : .secondary
    }

    // MARK: report

    @ViewBuilder private var reportSection: some View {
        if let error = model.analysisError {
            ErrorBox(message: error)
        } else if let an = model.analysis {
            VStack(alignment: .leading, spacing: 10) {
                Grid(alignment: .topLeading, horizontalSpacing: 10, verticalSpacing: 6) {
                    ForEach(an.checks) { check in
                        GridRow {
                            CheckIcon(ok: check.ok)
                            Text(check.name).fontWeight(.semibold)
                            Text(check.detail).foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
                if an.plan.changes {
                    (Text("Plan: ").foregroundStyle(Color.accentColor).fontWeight(.semibold)
                     + Text(an.plan.mode)
                     + Text("  (\(an.plan.steps.joined(separator: "; ")))").foregroundStyle(.secondary))
                        .fixedSize(horizontal: false, vertical: true)
                    if an.plan.video == "copy" && an.plan.audio != "encode" {
                        Text("Streams are copied untouched: lossless, takes seconds.")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                } else {
                    Label("Already compatible, nothing to convert.", systemImage: "checkmark.circle.fill")
                        .foregroundStyle(Palette.good)
                }
            }
            .card()
            .opacity(model.analysisPending ? 0.55 : 1)
        } else if model.currentMbps != nil {
            HStack(spacing: 8) {
                ProgressView().controlSize(.small)
                Text("Checking…").foregroundStyle(.secondary)
            }
        }
    }

    private var whenSection: some View {
        FormSection(title: "When should the movie start playing?") {
            VStack(alignment: .leading, spacing: 8) {
                RadioRow(selected: model.startMode == .full, action: { model.choose(startMode: .full) }) {
                    Text("Convert first, then play (recommended)")
                }
                RadioRow(selected: model.startMode == .onTheFly, action: { model.choose(startMode: .onTheFly) }) {
                    Text("Cast on the fly, while it converts (experimental)")
                }
            }
        }
    }

    private var footer: some View {
        HStack {
            Button("Back") { model.goBackToPick() }
                .controlSize(.large)
                .keyboardShortcut(.cancelAction)
            Spacer()
            if model.analysisPending { ProgressView().controlSize(.small) }
            Button(model.primaryTitle) { model.continueFromChoose() }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .keyboardShortcut(.defaultAction)
                .disabled(!model.canContinue)
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 12)
        .background(.bar)
    }
}

struct CheckIcon: View {
    let ok: Bool?

    var body: some View {
        switch ok {
        case .some(true):
            Image(systemName: "checkmark").foregroundStyle(Palette.good).fontWeight(.bold)
                .accessibilityLabel("Passed")
        case .some(false):
            Image(systemName: "xmark").foregroundStyle(Palette.bad).fontWeight(.bold)
                .accessibilityLabel("Needs fixing")
        case .none:
            Image(systemName: "exclamationmark").foregroundStyle(Palette.warn).fontWeight(.bold)
                .accessibilityLabel("Heads-up")
        }
    }
}

struct FactsCard: View {
    let scan: ScanResult
    let audio: AudioTrack?

    var body: some View {
        Grid(alignment: .topLeading, horizontalSpacing: 14, verticalSpacing: 5) {
            row("File") { Text(scan.name).fontWeight(.semibold).textSelection(.enabled) }
            row("Length") { Text("\(scan.durationText)   \(scan.sizeText)") }
            row("Video") { Text(scan.video.text) }
            if let audio { row("Audio") { Text(audio.label) } }
            if let b = scan.bitrate {
                row("Bitrate") {
                    Text("average \(Format.mbps(b.avgMbps)) Mbit/s, ")
                        + Text("peak \(Format.mbps(b.peakMbps)) Mbit/s").fontWeight(.semibold)
                }
            }
            row("Subtitles") { Text(scan.subtitleSummary) }
        }
        .card()
    }

    private func row<V: View>(_ label: String, @ViewBuilder _ value: () -> V) -> some View {
        GridRow(alignment: .firstTextBaseline) {
            Text(label).foregroundStyle(.secondary).gridColumnAlignment(.leading)
            value().fixedSize(horizontal: false, vertical: true)
        }
    }
}
