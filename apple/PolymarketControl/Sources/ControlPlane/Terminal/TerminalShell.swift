import LocalAuthentication
import SwiftUI

public struct TerminalShell: View {
    @ObservedObject var store: ControlStore
    @AppStorage("app.palette") private var paletteRawValue = AppPalette.graphiteIndigo.rawValue
    @State private var showInsights = false
    @State private var showSettings = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    public init(store: ControlStore) { self.store = store }
    private var palette: AppPalette { AppPalette(rawValue: paletteRawValue) ?? .graphiteIndigo }
    public var body: some View {
        Group { if store.hasFatal { FatalView(message: store.snapshot?.runtimeFatal ?? "Unknown error", palette: palette) } else if store.isWaitingForSnapshot { WaitingForCloudKitView(store: store, palette: palette) } else if store.isBooting { BootView(progress: store.snapshot?.bootProgress, palette: palette) } else { mainContent } }
            .tint(palette.accent).preferredColorScheme(.dark).background(palette.background.ignoresSafeArea())
            .sheet(isPresented: $store.showCommandPalette) { CommandPalette(store: store, palette: palette) }
            .sheet(isPresented: $showInsights) { NavigationStack { InsightsView(store: store, palette: palette) } }
            .sheet(isPresented: $showSettings) { SettingsView(paletteRawValue: $paletteRawValue, palette: palette) }
            .task { await store.bootstrap(); while !Task.isCancelled { try? await Task.sleep(for: .seconds(store.snapshot == nil ? 3 : 15)); await store.refresh() } }
            #if os(iOS)
            .onReceive(NotificationCenter.default.publisher(for: .controlSnapshotPushReceived)) { _ in Task { await store.refresh() } }
            #endif
    }
    private var mainContent: some View {
        NavigationStack {
            VStack(spacing: 0) {
                AppHeader(store: store, palette: palette, showInsights: $showInsights, showSettings: $showSettings)
                TabView(selection: $store.selectedDestination) {
                    HomeView(snapshot: store.snapshot, palette: palette).tag(AppDestination.home).tabItem { Label("Home", systemImage: AppDestination.home.icon) }
                    PositionsView(snapshot: store.snapshot, palette: palette) { position in CommandExecutor(store: store, slug: position.id, confirmSlug: position.id, outcome: position.outcome ?? "").run(.forceClose) }.tag(AppDestination.positions).tabItem { Label("Positions", systemImage: AppDestination.positions.icon) }
                    MarketsView(store: store, palette: palette).tag(AppDestination.markets).tabItem { Label("Markets", systemImage: AppDestination.markets.icon) }
                    FunnelView(snapshot: store.snapshot, palette: palette).tag(AppDestination.funnel).tabItem { Label("Funnel", systemImage: AppDestination.funnel.icon) }
                    ActivityView(snapshot: store.snapshot, palette: palette).tag(AppDestination.activity).tabItem { Label("Activity", systemImage: AppDestination.activity.icon) }
                }
            }.background(palette.background.ignoresSafeArea())
        }.refreshable { await store.refresh() }
    }
}

struct AppHeader: View { @ObservedObject var store: ControlStore; let palette: AppPalette; @Binding var showInsights: Bool; @Binding var showSettings: Bool; var body: some View { HStack(spacing: 14) { VStack(alignment: .leading, spacing: 3) { Text("Polymarket").font(.title2.weight(.bold)); Text(store.snapshot?.statusHeadline.isEmpty == false ? store.snapshot!.statusHeadline : "Your operator dashboard").font(.caption).foregroundStyle(AppTheme.secondary).lineLimit(1) }; Spacer(); if let snapshot = store.snapshot { StatusPill(text: snapshot.executionPaused ? "Paused" : snapshot.isStale ? "Stale" : "Live", color: AppTheme.statusColor(paused: snapshot.executionPaused, stale: snapshot.isStale, fatal: store.hasFatal)) }; Menu { Button { showInsights = true } label: { Label("Insights", systemImage: "chart.xyaxis.line") }; Button { showSettings = true } label: { Label("Appearance", systemImage: "paintpalette") }; Divider(); Button { store.showCommandPalette = true } label: { Label("Operator actions", systemImage: "slider.horizontal.3") } } label: { Image(systemName: "person.crop.circle").font(.title2) }.accessibilityLabel("Profile and settings") }.padding(.horizontal, 20).padding(.top, 12).padding(.bottom, 8) } }

struct StaleBanner: View { let generatedAt: Date; let palette: AppPalette; var body: some View { HStack(spacing: 8) { Image(systemName: "arrow.triangle.2.circlepath"); Text("Reconnecting · last update \(freshness(generatedAt))").font(.caption.weight(.medium)); Spacer() }.foregroundStyle(AppTheme.warning).padding(.horizontal, 20).padding(.vertical, 9).background(AppTheme.warning.opacity(0.12)) } }
struct WaitingForCloudKitView: View { @ObservedObject var store: ControlStore; let palette: AppPalette; var body: some View { VStack(spacing: 18) { Image(systemName: "wave.3.right").font(.system(size: 44)).foregroundStyle(palette.accent); Text("Connecting").font(.largeTitle.weight(.bold)); Text(store.connectionHint ?? "Looking for your latest runtime snapshot.").font(.subheadline).foregroundStyle(AppTheme.secondary).multilineTextAlignment(.center).padding(.horizontal, 28); Button("Try again") { Task { await store.refresh() } }.buttonStyle(.borderedProminent).tint(palette.accent) }.frame(maxWidth: .infinity, maxHeight: .infinity).background(palette.background.ignoresSafeArea()) } }
struct BootView: View { let progress: BootProgress?; let palette: AppPalette; var body: some View { VStack(spacing: 20) { Image(systemName: "sparkles").font(.system(size: 40)).foregroundStyle(palette.accent); Text("Preparing your dashboard").font(.title2.weight(.bold)); ProgressView(value: progress?.progress ?? 0.1).tint(palette.accent).padding(.horizontal, 40); Text(progress?.phase ?? "Starting runtime…").font(.subheadline).foregroundStyle(AppTheme.secondary) }.frame(maxWidth: .infinity, maxHeight: .infinity).background(palette.background.ignoresSafeArea()) } }
struct FatalView: View { let message: String; let palette: AppPalette; var body: some View { VStack(spacing: 16) { Image(systemName: "exclamationmark.octagon.fill").font(.system(size: 42)).foregroundStyle(AppTheme.loss); Text("Needs attention").font(.title2.weight(.bold)); Text(message).font(.subheadline).foregroundStyle(AppTheme.secondary).multilineTextAlignment(.center).padding(.horizontal, 24) }.frame(maxWidth: .infinity, maxHeight: .infinity).background(palette.background.ignoresSafeArea()) } }

struct SettingsView: View {
    @Binding var paletteRawValue: String
    let palette: AppPalette
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        NavigationStack {
            Form {
                Section("Appearance") {
                    ForEach(AppPalette.allCases) { option in
                        Button { paletteRawValue = option.rawValue } label: {
                            HStack { Circle().fill(option.accent).frame(width: 18, height: 18); Text(option.name); Spacer(); if paletteRawValue == option.rawValue { Image(systemName: "checkmark").foregroundStyle(option.accent) } }
                        }
                    }
                }
                Section("About") {
                    LabeledContent("Status", value: "CloudKit connected when live")
                    Text("The app observes the runtime and submits audited operator commands. Trading state remains on the Mac runtime.").font(.caption).foregroundStyle(.secondary)
                }
            }
            .scrollContentBackground(.hidden).background(palette.background).navigationTitle("Appearance")
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
        }
    }
}

struct CommandPalette: View {
    @ObservedObject var store: ControlStore
    let palette: AppPalette
    @Environment(\.dismiss) private var dismiss
    @State private var slug = ""
    @State private var confirmSlug = ""
    @State private var outcome = ""
    @State private var pendingAction: ControlAction?

    var body: some View {
        NavigationStack {
            Form {
                Section("Runtime") {
                    ForEach([ControlAction.pause, .resume, .tick], id: \.self) { action in
                        Button(action.label) { pendingAction = action }
                    }
                }
                Section("Diagnostics") {
                    Button(ControlAction.requestRca.label) { pendingAction = .requestRca }
                        .disabled(store.snapshot?.failureAnalysis?.rcaAvailable != true)
                }
                Section("Market actions") {
                    Button(ControlAction.watchAdd.label) { pendingAction = .watchAdd }
                    Button(ControlAction.watchRemove.label) { pendingAction = .watchRemove }
                    Button(ControlAction.forceClose.label) { pendingAction = .forceClose }
                }
                if let pendingAction,
                   pendingAction == .watchAdd || pendingAction == .watchRemove || pendingAction == .forceClose {
                    Section("Market") {
                        TextField("Market slug", text: $slug)
                        if pendingAction == .forceClose {
                            TextField("Outcome (for example YES)", text: $outcome)
                            TextField("Type slug to confirm", text: $confirmSlug)
                            Text("Force Close sells every share of this outcome at the current market price, or leaves it open if the full amount cannot fill.")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .navigationTitle("Operator actions")
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Close") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Submit") {
                        guard let action = pendingAction else { return }
                        CommandExecutor(store: store, slug: slug, confirmSlug: confirmSlug, outcome: outcome).run(action)
                        dismiss()
                    }
                    .disabled(pendingAction == nil
                        || (pendingAction?.requiresTypedSlug == true && slug != confirmSlug)
                        || (pendingAction == .forceClose && outcome.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty))
                }
            }
            .presentationDetents([.medium, .large])
        }
    }
}

@MainActor struct CommandExecutor {
    let store: ControlStore
    var slug = ""
    var confirmSlug = ""
    var outcome = ""

    func run(_ action: ControlAction) {
        let send: () -> Void = {
            var payload: [String: String] = [:]
            if [.watchAdd, .watchRemove, .forceClose].contains(action) {
                payload["slug"] = slug.isEmpty ? confirmSlug : slug
            }
            if action == .forceClose { payload["outcome"] = outcome.trimmingCharacters(in: .whitespacesAndNewlines) }
            Task { try? await store.send(action, payload: payload, confirmed: true) }
        }
        if action.requiresConfirmation || action.requiresTypedSlug {
            let context = LAContext()
            guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: nil) else { return }
            context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: "Confirm \(action.label)") { ok, _ in
                guard ok else { return }
                send()
            }
        } else {
            send()
        }
    }
}
