import Foundation
import SwiftData
#if os(iOS)
import CloudKit
#endif

@Model public final class CachedControlSnapshot {
    public var generatedAt: Date
    public var payload: Data
    public init(snapshot: ControlSnapshot) throws {
        generatedAt = snapshot.generatedAt
        payload = try ControlSnapshotPayload.encode(snapshot)
    }
    public func decode() throws -> ControlSnapshot? { try ControlSnapshotPayload.decode(payload) }
}

@MainActor public final class ControlStore: ObservableObject {
    @Published public private(set) var snapshot: ControlSnapshot?
    @Published public var selectedDestination: AppDestination = .home
    @Published public var showCommandPalette = false
    @Published public private(set) var connectionHint: String?
    @Published public private(set) var lastRefreshAttempt: Date?
    private let relay: any CommandRelay
    private let notifications: any NotificationScheduling
    private let persistenceURL: URL
    private var seenFillIDs: Set<String> = []
    private var lastFatal: String?
    private var refreshInFlight = false
    private var refreshPending = false

    public init(
        relay: some CommandRelay,
        notifications: some NotificationScheduling = ImportantNotificationScheduler(),
        persistenceURL: URL? = nil
    ) {
        self.relay = relay
        self.notifications = notifications
        self.persistenceURL = persistenceURL ?? FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("PolymarketControl/last_snapshot.json")
        loadCachedSnapshot()
    }

    public func bootstrap() async {
        // Show cached snapshot instantly (loadCachedSnapshot in init), then one fetch.
        await refresh()
        // Housekeeping must not block first paint.
        Task { try? await relay.ensureSnapshotSubscription() }
    }

    public func refresh() async {
        guard !refreshInFlight else {
            refreshPending = true
            return
        }

        refreshInFlight = true
        defer { refreshInFlight = false }
        repeat {
            refreshPending = false
            await refreshOnce()
        } while refreshPending
    }

    private func refreshOnce() async {
        lastRefreshAttempt = .now
        do {
            guard let value = try await relay.latestSnapshot() else {
                snapshot?.isStale = true
                connectionHint = """
                No snapshot in this iPhone's iCloud account yet.
                Mac "published" only means the relay wrote to the Mac's signed-in Apple ID.
                Settings → Apple ID must be the same on Mac and iPhone, with iCloud Drive on.
                """
                return
            }
            var copy = value
            copy.history = Array(copy.history.sorted { $0.id > $1.id }.prefix(30))
            await handleSideEffects(previous: snapshot, next: copy)
            snapshot = copy
            persist(copy)
            connectionHint = nil
        } catch {
            snapshot?.isStale = true
            connectionHint = "CloudKit error: \(error.localizedDescription)"
        }
    }

    public func send(_ action: ControlAction, payload: [String: String] = [:], confirmed: Bool) async throws {
        try await relay.submit(RemoteCommand(action: action, payload: payload, authenticated: confirmed))
    }

    public var isWaitingForSnapshot: Bool { snapshot == nil }

    public var isBooting: Bool {
        guard let snapshot else { return false }
        if snapshot.runtimeFatal != nil { return false }
        if snapshot.loadoutComplete { return false }
        // A live heartbeat or post-loadout runtime status means loadout finished.
        if snapshot.runtimeHealth == "running" || snapshot.runtimeHealth == "degraded" { return false }
        return true
    }

    public var hasFatal: Bool { snapshot?.runtimeFatal != nil }

    private func handleSideEffects(previous: ControlSnapshot?, next: ControlSnapshot) async {
        if let fatal = next.runtimeFatal, fatal != lastFatal {
            lastFatal = fatal
            await notifications.notify(title: "Runtime fatal", body: fatal)
        }
        for fill in next.recentFills where !seenFillIDs.contains(fill.id) {
            seenFillIDs.insert(fill.id)
            if previous != nil {
                await notifications.notify(
                    title: "Fill: \(fill.marketSlug)",
                    body: "\(fill.action ?? "trade") @ \(fill.fillPrice.map { String(format: "%.3f", $0) } ?? "?")"
                )
            }
        }
        #if os(iOS)
        TerminalLiveActivityManager.update(from: next)
        #endif
    }

    private func persist(_ value: ControlSnapshot) {
        do {
            try FileManager.default.createDirectory(at: persistenceURL.deletingLastPathComponent(), withIntermediateDirectories: true)
            try ControlSnapshotPayload.encode(value).write(to: persistenceURL)
        } catch {}
    }

    private func loadCachedSnapshot() {
        guard let data = try? Data(contentsOf: persistenceURL),
              let cached = try? ControlSnapshotPayload.decode(data) else { return }
        var copy = cached
        copy.isStale = true
        // Stale boot flags from a prior session must not trap the UI on reconnect.
        if !copy.loadoutComplete {
            copy.loadoutComplete = true
        }
        snapshot = copy
        seenFillIDs = Set(cached.recentFills.map(\.id))
    }
}
