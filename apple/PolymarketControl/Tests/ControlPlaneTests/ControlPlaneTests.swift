import XCTest
@testable import ControlPlane

final class ControlPlaneTests: XCTestCase {
    func testRefreshCoalescesConcurrentCloudKitNotifications() async throws {
        let relay = BlockingRelay(snapshot: ControlSnapshot(
            executionPaused: false, generatedAt: .now, openPositions: 0, pnl: 0, watchedMarkets: []
        ))
        let cacheURL = FileManager.default.temporaryDirectory
            .appendingPathComponent("ControlPlaneTests-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: cacheURL) }
        let store = await MainActor.run {
            ControlStore(relay: relay, notifications: NoopNotifications(), persistenceURL: cacheURL)
        }

        let firstRefresh = Task { await store.refresh() }
        await relay.waitForFirstFetch()
        let queuedRefreshes = await MainActor.run {
            (0..<20).map { _ in Task { await store.refresh() } }
        }
        await Task.yield()
        await relay.releaseFirstFetch()
        await firstRefresh.value
        for refresh in queuedRefreshes { await refresh.value }

        let fetchCount = await relay.fetchCount()
        XCTAssertEqual(fetchCount, 2)
    }

    func testCoalescingStateUpdaterSkipsDuplicatesAndKeepsOnlyNewestPendingState() async {
        let recorder = StateUpdateRecorder()
        let updater = await MainActor.run {
            CoalescingStateUpdater<Int> { value in
                await recorder.record(value)
                if value == 1 { await recorder.waitForRelease() }
                return true
            }
        }

        await MainActor.run { updater.submit(1) }
        await recorder.waitForFirstValue()
        await MainActor.run {
            updater.submit(1)
            updater.submit(2)
            updater.submit(3)
            updater.submit(3)
        }
        await recorder.release()
        await recorder.waitForValueCount(2)

        let values = await recorder.values()
        XCTAssertEqual(values, [1, 3])
    }

    func testCommandHasFiveMinuteExpiry() {
        let now = Date(timeIntervalSince1970: 1_000)
        let command = RemoteCommand(action: .pause, now: now, authenticated: true)
        XCTAssertEqual(command.expiresAt.timeIntervalSince(command.createdAt), 300)
        XCTAssertTrue(ControlAction.resume.requiresConfirmation)
    }

    func testTickDoesNotRequireConfirmation() {
        XCTAssertFalse(ControlAction.tick.requiresConfirmation)
        XCTAssertTrue(ControlAction.forceClose.requiresTypedSlug)
        XCTAssertTrue(ControlAction.requestRca.requiresConfirmation)
        XCTAssertFalse(ControlAction.requestRca.requiresTypedSlug)
        XCTAssertEqual(ControlAction.requestRca.rawValue, "requestRca")
    }

    func testExtendedSnapshotToleratesMissingNewFields() throws {
        let json = """
        {"executionPaused":false,"generatedAt":1000,"isStale":false,"openPositions":0,"pnl":0,"watchedMarkets":[]}
        """
        let decoded = try JSONDecoder().decode(ControlSnapshot.self, from: Data(json.utf8))
        XCTAssertTrue(decoded.equitySeries.isEmpty)
        XCTAssertTrue(decoded.recentFills.isEmpty)
        XCTAssertNil(decoded.funnel)
    }

    func testForceCloseActionEncodesInRemoteCommand() {
        let command = RemoteCommand(action: .forceClose, payload: ["slug": "fed"], authenticated: true)
        XCTAssertEqual(command.action.rawValue, "forceClose")
        XCTAssertEqual(command.payload["slug"], "fed")
    }

    func testConcreteLocalIngressCallsCredentialFreePythonSeam() async throws {
        let log = InvocationLog()
        let ingress = LocalPythonSQLiteIngress(python: "/usr/bin/python3", databasePath: "/tmp/bot.sqlite3") { executable, args in
            log.set([executable] + args)
            return Data("{\"command_id\":\"remote:record\",\"status\":\"pending\"}".utf8)
        }
        try await ingress.deliver(RemoteCommand(id: "record", action: .pause, authenticated: true))
        let invoked = log.get()
        XCTAssertTrue(invoked.contains("ops.commands"))
        XCTAssertTrue(invoked.contains("--confirmed"))
        XCTAssertFalse(invoked.joined().contains("PRIVATE_KEY"))
    }

    func testExpandedDashboardContractRetainsCatalogAndDecisionSummaries() throws {
        let snapshot = ControlSnapshot(executionPaused: true, generatedAt: .now, openPositions: 1, pnl: 4.2, watchedMarkets: ["fed"], runtimeHealth: "running", walletBalance: 100, recentDecisions: [.init(id: "d1", marketSlug: "fed", status: "ENTRY_ACCEPTED")], marketCatalog: [.init(id: "fed", question: "Fed?", yesPrice: 0.6, noPrice: 0.4)])
        let roundTrip = try XCTUnwrap(ControlSnapshotPayload.decode(try ControlSnapshotPayload.encode(snapshot)))
        XCTAssertEqual(roundTrip.runtimeHealth, "running")
        XCTAssertEqual(roundTrip.recentDecisions.first?.id, "d1")
        XCTAssertEqual(roundTrip.marketCatalog.first?.id, "fed")
    }

    func testCloudKitEnvelopeMatchesEntitlementsAndStableSnapshotRecord() throws {
        let entitlements = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("PolymarketControl.entitlements")
        let text = try String(contentsOf: entitlements, encoding: .utf8)
        XCTAssertTrue(text.contains(CloudKitControlContract.containerIdentifier))
        XCTAssertEqual(CloudKitControlContract.snapshotRecordName, "latest")
        XCTAssertEqual(CloudKitControlContract.snapshotRecordType, "ControlSnapshot")
        XCTAssertEqual(CloudKitControlContract.payloadSchemaVersion, 2)
        XCTAssertNotEqual(CloudKitControlContract.containerIdentifier, "iCloud.com.andresmanrique.polymarketbot.relay")
    }

    func testCloudKitNumericFlagsAcceptInt64AndSnapshotPayloadAcceptsJSONString() throws {
        XCTAssertTrue(ControlRecordValue.isAuthenticatedFlag(Int64(1)))
        XCTAssertFalse(ControlRecordValue.isAuthenticatedFlag(Int64(0)))
        XCTAssertFalse(ControlRecordValue.isAuthenticatedFlag(nil))

        let snapshot = ControlSnapshot(executionPaused: false, generatedAt: Date(timeIntervalSince1970: 1_000), openPositions: 2, pnl: 3, watchedMarkets: ["fed"])
        let encoded = try ControlSnapshotPayload.encode(snapshot)
        let fromBytes = try ControlSnapshotPayload.decode(encoded)
        let fromString = try ControlSnapshotPayload.decode(String(data: encoded, encoding: .utf8))
        XCTAssertEqual(fromBytes?.openPositions, 2)
        XCTAssertEqual(fromString?.openPositions, 2)
        XCTAssertEqual(fromBytes?.generatedAt.timeIntervalSince1970, 1_000)
    }

    func testReconstructedCommandKeepsCloudKitExpiryInsteadOfRecomputingIt() {
        let created = Date(timeIntervalSince1970: 1_000)
        let storedExpiry = created.addingTimeInterval(299)
        let command = RemoteCommand(id: "ck-1", action: .pause, now: created, expiresAt: storedExpiry, authenticated: true)
        XCTAssertEqual(command.expiresAt, storedExpiry)
        XCTAssertNotEqual(command.expiresAt.timeIntervalSince(command.createdAt), 300)
    }

    func testCloudKitSnapshotPayloadRoundTripsActivityAndEquitySeries() throws {
        let ts = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-09-08T11:11:28+00:00"))
        var snapshot = ControlSnapshot(
            executionPaused: false, generatedAt: ts, openPositions: 0, pnl: 1.0, watchedMarkets: []
        )
        snapshot.recentActivity = [
            ActivityLogEntry(id: "a1", level: "INFO", message: "Tick complete", timestamp: ts),
        ]
        snapshot.equitySeries = [EquityPoint(id: ts, equity: 100, totalPnl: 1)]
        let encoded = try ControlSnapshotPayload.encode(snapshot)
        let decoded = try XCTUnwrap(ControlSnapshotPayload.decode(encoded))
        XCTAssertEqual(decoded.recentActivity.first?.message, "Tick complete")
        XCTAssertEqual(decoded.equitySeries.first?.equity, 100)
    }

    #if os(macOS)
    func testPythonReducedSnapshotContractDecodesIntoControlSnapshot() throws {
        let json = """
        {
          "execution": {"mode": "live", "paused": true},
          "generated_at": "2026-09-08T11:11:28+00:00",
          "history": [{"open_positions": 1, "recorded_at": "2026-09-08T11:11:28+00:00", "total_pnl": 2.5}],
          "market_catalog": [{"end_time": null, "no_price": 0.4, "question": "Fed?", "slug": "fed", "yes_price": 0.6}],
          "open_positions": [{"current_price": null, "market_slug": "fed", "outcome": null, "question": "Fed?", "stake": null, "total_pnl": 1.0}],
          "pnl_summary": {"realized_pnl": null, "total_pnl": 12.5, "unrealized_pnl": null},
          "recent_decisions": [{"action": null, "created_at": null, "decision_id": "d1", "market_slug": "fed", "question": null, "reason": null, "status": "ENTRY_ACCEPTED"}],
          "runtime": {
            "headline": "healthy",
            "health": "running",
            "heartbeat": {"generated_at": "2026-09-08T11:11:28+00:00", "tick": 7, "tick_interval": 2.0},
            "loadout_complete": false
          },
          "terminal_command_outcome": {"command_id": "remote:1", "result": {"kind": "pause", "ok": true}},
          "wallet_summary": {"collateral_balance": 100.0, "equity": null, "position_value": null},
          "watchlist": [{"lane": "long_book", "slug": "fed"}]
        }
        """
        let projection = try JSONDecoder().decode(ReducedControlProjection.self, from: Data(json.utf8))
        let generated = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-09-08T11:11:28+00:00"))
        let snapshot = try XCTUnwrap(projection.controlSnapshot(now: generated.addingTimeInterval(1)))
        XCTAssertTrue(snapshot.executionPaused)
        XCTAssertEqual(snapshot.openPositions, 1)
        XCTAssertEqual(snapshot.pnl, 12.5)
        XCTAssertEqual(snapshot.watchedMarkets, ["fed"])
        XCTAssertEqual(snapshot.runtimeHealth, "running")
        XCTAssertEqual(snapshot.walletBalance, 100)
        XCTAssertEqual(snapshot.recentDecisions.first?.id, "d1")
        XCTAssertEqual(snapshot.marketCatalog.first?.id, "fed")
        XCTAssertEqual(snapshot.history.first?.pnl, 2.5)
        XCTAssertFalse(snapshot.isStale)
        try assertCloudKitPayloadRoundTrips(snapshot)
    }

    func testPythonProjectionCloudKitPayloadRoundTripsWithExtendedFields() throws {
        let json = """
        {
          "execution": {"mode": "live", "paused": false},
          "generated_at": "2026-09-08T11:11:28+00:00",
          "recent_activity": [
            {"level": "INFO", "message": "Generated 1 trade candidates.", "timestamp": "2026-09-08T11:11:27+00:00"}
          ],
          "equity_series": [{"equity": 100.0, "recorded_at": "2026-09-08T11:11:28+00:00", "total_pnl": 2.5}],
          "recent_fills": [],
          "history": [],
          "market_catalog": [],
          "open_positions": [],
          "pnl_summary": {"total_pnl": 2.5},
          "recent_decisions": [],
          "runtime": {"health": "running", "headline": "ok", "loadout_complete": true},
          "wallet_summary": {},
          "watchlist": []
        }
        """
        let projection = try JSONDecoder().decode(ReducedControlProjection.self, from: Data(json.utf8))
        let generated = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-09-08T11:11:28+00:00"))
        let snapshot = try XCTUnwrap(projection.controlSnapshot(now: generated.addingTimeInterval(1)))
        XCTAssertEqual(snapshot.recentActivity.first?.message, "Generated 1 trade candidates.")
        try assertCloudKitPayloadRoundTrips(snapshot)
    }

    func testPythonProjectionCloudKitPayloadRoundTripsWithFunnelSummary() throws {
        let json = """
        {
          "execution": {"mode": "live", "paused": false},
          "generated_at": "2026-09-08T11:11:28+00:00",
          "funnel": {
            "candidate_count": 438,
            "tick_candidate_count": 100,
            "accepted_decision_count": 12,
            "rejected_decision_count": 426,
            "watching_decision_count": 219,
            "hold_count": 1,
            "fast_position_count": 1,
            "long_position_count": 0,
            "live_open_exposure": 4.58
          },
          "equity_series": [],
          "recent_fills": [],
          "history": [],
          "market_catalog": [],
          "open_positions": [],
          "pnl_summary": {"total_pnl": 0.0},
          "recent_decisions": [
            {"action": "BUY", "decision_id": "c1", "market_slug": "fed-rates", "question": "Fed cut?", "reason": "model prob 0.65 > 0.40", "status": "BUY"}
          ],
          "runtime": {"health": "running", "headline": "ok", "loadout_complete": true},
          "wallet_summary": {},
          "watchlist": []
        }
        """
        let projection = try JSONDecoder().decode(ReducedControlProjection.self, from: Data(json.utf8))
        let generated = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-09-08T11:11:28+00:00"))
        let snapshot = try XCTUnwrap(projection.controlSnapshot(now: generated.addingTimeInterval(1)))
        let funnel = try XCTUnwrap(snapshot.funnel)
        XCTAssertEqual(funnel.candidateCount, 438)
        XCTAssertEqual(funnel.tickCandidateCount, 100)
        XCTAssertEqual(funnel.acceptedDecisionCount, 12)
        XCTAssertEqual(funnel.rejectedDecisionCount, 426)
        XCTAssertEqual(funnel.watchingDecisionCount, 219)
        XCTAssertEqual(funnel.holdCount, 1)
        XCTAssertEqual(funnel.fastPositionCount, 1)
        XCTAssertEqual(funnel.longPositionCount, 0)
        XCTAssertEqual(funnel.liveOpenExposure, 4.58)
        XCTAssertEqual(snapshot.recentDecisions.first?.marketSlug, "fed-rates")
        try assertCloudKitPayloadRoundTrips(snapshot)
    }

    private func assertCloudKitPayloadRoundTrips(_ snapshot: ControlSnapshot) throws {
        let encoded = try ControlSnapshotPayload.encode(snapshot)
        let decoded = try XCTUnwrap(ControlSnapshotPayload.decode(encoded))
        XCTAssertEqual(decoded.generatedAt.timeIntervalSince1970, snapshot.generatedAt.timeIntervalSince1970, accuracy: 1)
        XCTAssertEqual(decoded.recentActivity.count, snapshot.recentActivity.count)
        XCTAssertEqual(decoded.equitySeries.count, snapshot.equitySeries.count)
    }

    func testMacRelayPublishesOnlyNewSnapshotsAndForwardsCommands() async throws {
        let cloud = FakeCloud()
        let source = FakeSource(snapshot: sampleSnapshot())
        let relay = MacCloudKitRelay(cloud: cloud, source: source, ingress: FakeIngress())

        let firstPublished = try await relay.publishLatestOnce()
        let duplicatePublished = try await relay.publishLatestOnce()
        try await relay.forwardCommandsOnce()
        let publishCount = await cloud.publishCount()
        let forwardCount = await cloud.forwardCount()

        XCTAssertTrue(firstPublished)
        XCTAssertFalse(duplicatePublished)
        XCTAssertEqual(publishCount, 1)
        XCTAssertEqual(forwardCount, 1)
    }

    func testMacRelayRetriesUnpublishedSnapshot() async throws {
        let cloud = FakeCloud(failPublishes: 1)
        let relay = MacCloudKitRelay(cloud: cloud, source: FakeSource(snapshot: sampleSnapshot()), ingress: FakeIngress())

        do { _ = try await relay.publishLatestOnce(); XCTFail("expected publish failure") } catch {}
        let retryPublished = try await relay.publishLatestOnce()
        let publishCount = await cloud.publishCount()
        XCTAssertTrue(retryPublished)
        XCTAssertEqual(publishCount, 2)
    }

    private func sampleSnapshot() -> ControlSnapshot {
        ControlSnapshot(executionPaused: false, generatedAt: Date(timeIntervalSince1970: 1_000), openPositions: 1, pnl: 1, watchedMarkets: [])
    }
    #endif
}

private final class InvocationLog: @unchecked Sendable {
    private let lock = NSLock(); private var value: [String] = []
    func set(_ value: [String]) { lock.lock(); defer { lock.unlock() }; self.value = value }
    func get() -> [String] { lock.lock(); defer { lock.unlock() }; return value }
}

private actor StateUpdateRecorder {
    private var recorded: [Int] = []
    private var firstValueWaiters: [CheckedContinuation<Void, Never>] = []
    private var countWaiters: [Int: [CheckedContinuation<Void, Never>]] = [:]
    private var releaseWaiters: [CheckedContinuation<Void, Never>] = []
    private var released = false

    func record(_ value: Int) {
        recorded.append(value)
        if recorded.count == 1 {
            firstValueWaiters.forEach { $0.resume() }
            firstValueWaiters = []
        }
        let readyCounts = countWaiters.keys.filter { recorded.count >= $0 }
        for count in readyCounts {
            countWaiters.removeValue(forKey: count)?.forEach { $0.resume() }
        }
    }

    func waitForFirstValue() async {
        guard recorded.isEmpty else { return }
        await withCheckedContinuation { firstValueWaiters.append($0) }
    }

    func waitForValueCount(_ count: Int) async {
        guard recorded.count < count else { return }
        await withCheckedContinuation { countWaiters[count, default: []].append($0) }
    }

    func waitForRelease() async {
        guard !released else { return }
        await withCheckedContinuation { releaseWaiters.append($0) }
    }

    func release() {
        released = true
        releaseWaiters.forEach { $0.resume() }
        releaseWaiters = []
    }

    func values() -> [Int] { recorded }
}

private struct NoopNotifications: NotificationScheduling {
    func notify(title: String, body: String) async {}
    func requestAuthorization() async {}
}

private actor BlockingRelay: CommandRelay {
    private let snapshot: ControlSnapshot
    private var calls = 0
    private var firstFetchWaiters: [CheckedContinuation<Void, Never>] = []
    private var releaseWaiters: [CheckedContinuation<Void, Never>] = []
    private var released = false

    init(snapshot: ControlSnapshot) { self.snapshot = snapshot }

    func submit(_ command: RemoteCommand) async throws {}
    func ensureSnapshotSubscription() async throws {}

    func latestSnapshot() async throws -> ControlSnapshot? {
        calls += 1
        if calls == 1 {
            firstFetchWaiters.forEach { $0.resume() }
            firstFetchWaiters = []
            guard !released else { return snapshot }
            await withCheckedContinuation { releaseWaiters.append($0) }
        }
        return snapshot
    }

    func waitForFirstFetch() async {
        guard calls == 0 else { return }
        await withCheckedContinuation { firstFetchWaiters.append($0) }
    }

    func releaseFirstFetch() {
        released = true
        releaseWaiters.forEach { $0.resume() }
        releaseWaiters = []
    }

    func fetchCount() -> Int { calls }
}

#if os(macOS)
private actor FakeCloud: ControlPlaneCloudTransport {
    private var publishes = 0; private var forwards = 0; private var remainingFailures: Int
    private var lastPublished: ControlSnapshot?
    init(failPublishes: Int = 0) { remainingFailures = failPublishes }
    func publish(_ snapshot: ControlSnapshot) async throws {
        publishes += 1
        if remainingFailures > 0 { remainingFailures -= 1; throw RelayTestError.failed }
        lastPublished = snapshot
    }
    func readPublishedSnapshot() async throws -> ControlSnapshot? { lastPublished }
    func forwardPendingCommands(to ingress: any RuntimeCommandIngress) async throws { forwards += 1 }
    func ensureSnapshotSubscription() async throws {}
    func publishCount() -> Int { publishes }
    func forwardCount() -> Int { forwards }
}

private actor FakeSource: ControlProjectionSource {
    private let snapshot: ControlSnapshot?
    init(snapshot: ControlSnapshot?) { self.snapshot = snapshot }
    func latestSnapshot() async throws -> ControlSnapshot? { snapshot }
}

private struct FakeIngress: RuntimeCommandIngress {
    func deliver(_ command: RemoteCommand) async throws {}
}

private enum RelayTestError: Error { case failed }
#endif
