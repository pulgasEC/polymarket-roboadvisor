import XCTest
@testable import ControlPlane

/// Canonical CloudKit contract tests. If these fail, the iPhone will CONNECT forever again.
/// Spec: `docs/cloudkit-control-contract.md`
final class CloudKitControlContractTests: XCTestCase {
    func testFrozenTransportIdentifiers() throws {
        XCTAssertEqual(CloudKitControlContract.containerIdentifier, "iCloud.com.andresmanrique.polymarketbot")
        XCTAssertEqual(CloudKitControlContract.snapshotRecordType, "ControlSnapshot")
        XCTAssertEqual(CloudKitControlContract.snapshotRecordName, "latest")
        XCTAssertEqual(CloudKitControlContract.payloadSchemaVersion, 2)
    }

    func testPayloadRoundTripSurvivesActivityAndEquitySeries() throws {
        let ts = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-09-08T11:11:28+00:00"))
        var snapshot = ControlSnapshot(
            executionPaused: false, generatedAt: ts, openPositions: 0, pnl: 1.0, watchedMarkets: []
        )
        snapshot.recentActivity = [
            ActivityLogEntry(id: "a1", level: "INFO", message: "Tick complete", timestamp: ts),
        ]
        snapshot.equitySeries = [EquityPoint(id: ts, equity: 100, totalPnl: 1)]
        XCTAssertNoThrow(try CloudKitSnapshotContract.verifyPayloadRoundTrip(snapshot))
    }

    func testForbiddenDefaultJSONEncoderBreaksPhoneDecode() throws {
        let ts = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-09-08T11:11:28+00:00"))
        var snapshot = ControlSnapshot(
            executionPaused: false, generatedAt: ts, openPositions: 0, pnl: 1.0, watchedMarkets: []
        )
        snapshot.recentActivity = [
            ActivityLogEntry(id: "a1", level: "INFO", message: "Tick complete", timestamp: ts),
        ]
        let forbidden = try JSONEncoder().encode(snapshot)
        XCTAssertThrowsError(try ControlSnapshotPayload.decode(forbidden))
    }

    func testMacRelayPublishFailsWhenReadBackMissing() async throws {
        let cloud = ContractFakeCloud(withholdReadBack: true)
        let relay = MacCloudKitRelay(
            cloud: cloud,
            source: ContractFakeSource(snapshot: sampleSnapshot()),
            ingress: ContractFakeIngress()
        )
        do {
            _ = try await relay.publishLatestOnce()
            XCTFail("publish must fail closed on contract violation")
        } catch let violation as CloudKitContractViolation {
            XCTAssertEqual(violation, .readBackMissing)
        }
    }

    func testMacRelayPublishSucceedsWhenReadBackMatches() async throws {
        let cloud = ContractFakeCloud()
        let relay = MacCloudKitRelay(
            cloud: cloud,
            source: ContractFakeSource(snapshot: sampleSnapshot()),
            ingress: ContractFakeIngress()
        )
        let published = try await relay.publishLatestOnce()
        let publishCount = await cloud.publishCount()
        XCTAssertTrue(published)
        XCTAssertEqual(publishCount, 1)
    }

    #if os(macOS)
    func testPythonProjectionMustPassCloudKitContract() throws {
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
        XCTAssertNoThrow(try CloudKitSnapshotContract.verifyPayloadRoundTrip(snapshot))
    }
    #endif

    private func sampleSnapshot() -> ControlSnapshot {
        ControlSnapshot(
            executionPaused: false,
            generatedAt: Date(timeIntervalSince1970: 1_000),
            openPositions: 1,
            pnl: 1,
            watchedMarkets: []
        )
    }
}

#if os(macOS)
private actor ContractFakeCloud: ControlPlaneCloudTransport {
    private var publishes = 0
    private var lastPublished: ControlSnapshot?
    private let withholdReadBack: Bool

    init(withholdReadBack: Bool = false) {
        self.withholdReadBack = withholdReadBack
    }

    func publish(_ snapshot: ControlSnapshot) async throws {
        publishes += 1
        lastPublished = snapshot
    }

    func readPublishedSnapshot() async throws -> ControlSnapshot? {
        withholdReadBack ? nil : lastPublished
    }

    func forwardPendingCommands(to ingress: any RuntimeCommandIngress) async throws {}
    func ensureSnapshotSubscription() async throws {}
    func publishCount() -> Int { publishes }
}

private actor ContractFakeSource: ControlProjectionSource {
    private let snapshot: ControlSnapshot?
    init(snapshot: ControlSnapshot?) { self.snapshot = snapshot }
    func latestSnapshot() async throws -> ControlSnapshot? { snapshot }
}

private struct ContractFakeIngress: RuntimeCommandIngress {
    func deliver(_ command: RemoteCommand) async throws {}
}
#endif
