#if os(macOS)
import Foundation

struct ReducedControlProjection: Decodable {
    enum JSONValue: Codable {
        case object([String: JSONValue]), array([JSONValue]), string(String), number(Double), bool(Bool), null
        init(from decoder: any Decoder) throws {
            let container = try decoder.singleValueContainer()
            if container.decodeNil() { self = .null }
            else if let value = try? container.decode(Bool.self) { self = .bool(value) }
            else if let value = try? container.decode(Double.self) { self = .number(value) }
            else if let value = try? container.decode(String.self) { self = .string(value) }
            else if let value = try? container.decode([String: JSONValue].self) { self = .object(value) }
            else { self = .array(try container.decode([JSONValue].self)) }
        }
        func encode(to encoder: any Encoder) throws {
            var container = encoder.singleValueContainer()
            switch self {
            case .object(let value): try container.encode(value)
            case .array(let value): try container.encode(value)
            case .string(let value): try container.encode(value)
            case .number(let value): try container.encode(value)
            case .bool(let value): try container.encode(value)
            case .null: try container.encodeNil()
            }
        }
    }
    struct Runtime: Decodable {
        let health: String?; let headline: String?; let heartbeat: Heartbeat?; let loadoutComplete: Bool?
        let boot: Boot?; let fatal: Fatal?
        enum CodingKeys: String, CodingKey {
            case health, headline, heartbeat; case loadoutComplete = "loadout_complete"; case boot, fatal
        }
    }
    struct Boot: Decodable { let complete: Bool?; let phase: String?; let progress: Double? }
    struct Fatal: Decodable { let message: String?; let error_type: String? }
    struct Heartbeat: Decodable {
        let generatedAt: String?; let tickInterval: Double?
        enum CodingKeys: String, CodingKey { case generatedAt = "generated_at"; case tickInterval = "tick_interval" }
    }
    struct Execution: Decodable { let mode: String?; let paused: Bool? }
    struct Wallet: Decodable {
        let collateralBalance: Double?; let equity: Double?
        enum CodingKeys: String, CodingKey { case collateralBalance = "collateral_balance"; case equity }
    }
    struct Pnl: Decodable {
        let totalPnl: Double?; let realizedPnl: Double?; let unrealizedPnl: Double?
        enum CodingKeys: String, CodingKey { case totalPnl = "total_pnl"; case realizedPnl = "realized_pnl"; case unrealizedPnl = "unrealized_pnl" }
    }
    struct Watch: Decodable {
        let slug: String?
        enum CodingKeys: String, CodingKey { case slug, marketSlug = "market_slug" }
        init(from decoder: any Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            slug = try container.decodeIfPresent(String.self, forKey: .slug) ?? container.decodeIfPresent(String.self, forKey: .marketSlug)
        }
    }
    struct Position: Decodable {
        let marketSlug: String?; let question: String?; let outcome: String?; let stake: Double?
        let currentPrice: Double?; let totalPnl: Double?; let unrealizedPnl: Double?; let lane: String?; let status: String?
        let slPrice: Double?; let tpPrice: Double?
        enum CodingKeys: String, CodingKey {
            case marketSlug = "market_slug", question, outcome, stake, currentPrice = "current_price"
            case totalPnl = "total_pnl", unrealizedPnl = "unrealized_pnl", lane, status
            case slPrice = "sl_price", tpPrice = "tp_price"
        }
    }
    struct Decision: Decodable {
        let decisionId: String?; let marketSlug: String?; let status: String?; let reason: String?; let action: String?; let decisionSource: String?
        enum CodingKeys: String, CodingKey {
            case decisionId = "decision_id"; case marketSlug = "market_slug"; case status, decision, reason, action
            case decisionSource = "decision_source"
        }
        init(from decoder: any Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            decisionId = try c.decodeIfPresent(String.self, forKey: .decisionId)
            marketSlug = try c.decodeIfPresent(String.self, forKey: .marketSlug)
            let s = try c.decodeIfPresent(String.self, forKey: .status)
            let d = try c.decodeIfPresent(String.self, forKey: .decision)
            status = s ?? d
            reason = try c.decodeIfPresent(String.self, forKey: .reason)
            action = try c.decodeIfPresent(String.self, forKey: .action)
            decisionSource = try c.decodeIfPresent(String.self, forKey: .decisionSource)
        }
    }
    struct Market: Decodable {
        let slug: String?; let question: String?; let yesPrice: Double?; let noPrice: Double?
        enum CodingKeys: String, CodingKey { case slug, question; case yesPrice = "yes_price"; case noPrice = "no_price" }
    }
    struct History: Decodable {
        let recordedAt: String?; let totalPnl: Double?; let openPositions: Int?
        enum CodingKeys: String, CodingKey { case recordedAt = "recorded_at"; case totalPnl = "total_pnl"; case openPositions = "open_positions" }
    }
    struct EquitySeries: Decodable {
        let recordedAt: String?; let equity: Double?; let totalPnl: Double?
        enum CodingKeys: String, CodingKey { case recordedAt = "recorded_at"; case equity; case totalPnl = "total_pnl" }
    }
    struct Funnel: Decodable {
        let candidateCount: Int?; let tickCandidateCount: Int?; let acceptedDecisionCount: Int?
        let rejectedDecisionCount: Int?; let watchingDecisionCount: Int?; let holdCount: Int?
        let fastPositionCount: Int?; let longPositionCount: Int?; let liveOpenExposure: Double?
        enum CodingKeys: String, CodingKey {
            case candidateCount = "candidate_count"; case tickCandidateCount = "tick_candidate_count"
            case acceptedDecisionCount = "accepted_decision_count"; case rejectedDecisionCount = "rejected_decision_count"
            case watchingDecisionCount = "watching_decision_count"; case holdCount = "hold_count"
            case fastPositionCount = "fast_position_count"; case longPositionCount = "long_position_count"
            case liveOpenExposure = "live_open_exposure"
        }
    }
    struct HealthDetailRow: Decodable {
        let pollHealth: String?; let tickInterval: Double?; let lastTickSeconds: Double?
        let gatewayStatus: String?; let localLlmBudget: String?
        let pipeline: PipelineHealthRow?
        enum CodingKeys: String, CodingKey {
            case pollHealth = "poll_health"; case tickInterval = "tick_interval"
            case lastTickSeconds = "last_tick_seconds"; case gatewayStatus = "gateway_status"
            case localLlmBudget = "local_llm_budget", pipeline
        }
    }
    struct PipelineHealthRow: Decodable {
        let status: String?; let entryBlockedReason: String?; let extractionAgeSeconds: Double?; let proposalAgeSeconds: Double?; let liveWorkerError: String?; let statisticsWorkerError: String?; let archiveError: String?; let archivedDay: String?
        enum CodingKeys: String, CodingKey {
            case status, entryBlockedReason = "entry_blocked_reason"
            case extractionAgeSeconds = "extraction_age_seconds", proposalAgeSeconds = "proposal_age_seconds"
            case liveWorkerError = "live_worker_error", statisticsWorkerError = "statistics_worker_error"
            case archiveError = "archive_error", archivedDay = "archived_day"
        }
    }
    struct FailureAnalysis: Decodable {
        let status: String?; let summary: String?; let topFindings: [String]?; let topCategories: [String]?; let validationStatus: String?; let rcaAvailable: Bool?
        enum CodingKeys: String, CodingKey {
            case status = "failure_analysis_status"; case summary = "failure_analysis_summary"
            case topFindings = "failure_analysis_top_findings"; case topCategories = "failure_analysis_top_categories"
            case validationStatus = "failure_analysis_validation_status"
            case rcaAvailable = "failure_analysis_rca_available"
        }
    }
    struct ReconciliationArtifact: Decodable {
        let incidentId: String?; let attempt: Int?; let createdAt: String?; let status: String?; let localPath: String?
        enum CodingKeys: String, CodingKey {
            case incidentId = "incident_id", attempt, createdAt = "created_at", status, localPath = "local_path"
        }
    }
    struct Reconciliation: Decodable {
        let health: String?; let checkedAt: String?; let discrepancyCount: Int?; let artifacts: [ReconciliationArtifact]?
        enum CodingKeys: String, CodingKey {
            case health = "accounting_health", checkedAt = "accounting_checked_at"
            case discrepancyCount = "accounting_discrepancy_count", artifacts = "reconciliation_artifacts"
        }
    }
    struct Fill: Decodable {
        let fillId: String?; let marketSlug: String?; let outcome: String?; let action: String?
        let fillPrice: Double?; let shares: Double?; let createdAt: String?
        enum CodingKeys: String, CodingKey {
            case fillId = "fill_id"; case marketSlug = "market_slug"; case outcome, action
            case fillPrice = "fill_price"; case shares; case createdAt = "created_at"
        }
    }
    struct Activity: Decodable {
        let timestamp: String?; let level: String?; let message: String?
    }

    let generatedAt: String?
    let runtime: Runtime?; let execution: Execution?; let walletSummary: Wallet?; let pnlSummary: Pnl?
    let openPositions: [Position]?; let watchlist: [Watch]?; let recentDecisions: [Decision]?
    let marketCatalog: [Market]?; let terminalCommandOutcome: [String: JSONValue]?; let history: [History]?
    let equitySeries: [EquitySeries]?; let recentFills: [Fill]?; let recentActivity: [Activity]?; let funnel: Funnel?; let healthDetail: HealthDetailRow?
    let failureAnalysis: FailureAnalysis?
    let reconciliation: Reconciliation?

    enum CodingKeys: String, CodingKey {
        case generatedAt = "generated_at", runtime, execution
        case walletSummary = "wallet_summary", pnlSummary = "pnl_summary"
        case openPositions = "open_positions", watchlist
        case recentDecisions = "recent_decisions", marketCatalog = "market_catalog"
        case terminalCommandOutcome = "terminal_command_outcome", history
        case equitySeries = "equity_series", recentFills = "recent_fills", recentActivity = "recent_activity", funnel
        case healthDetail = "health_detail", failureAnalysis = "failure_analysis", reconciliation
    }

    func controlSnapshot(now: Date = .now) -> ControlSnapshot? {
        guard let generatedAt, let generated = Self.date(from: generatedAt) else { return nil }
        let heartbeatDate = runtime?.heartbeat?.generatedAt.flatMap(Self.date(from:))
        let heartbeatAge = now.timeIntervalSince(heartbeatDate ?? generated)
        let staleAfter = max(20, ((runtime?.heartbeat?.tickInterval ?? 2) * 3) + 10)
        let outcome = terminalCommandOutcome.flatMap { try? JSONEncoder().encode($0) }.flatMap { String(data: $0, encoding: .utf8) }
        var snapshot = ControlSnapshot(
            executionPaused: execution?.paused ?? false, generatedAt: generated,
            isStale: heartbeatAge > staleAfter, openPositions: openPositions?.count ?? 0,
            pnl: pnlSummary?.totalPnl ?? 0, watchedMarkets: watchlist?.compactMap(\.slug) ?? [],
            terminalOutcome: outcome,
            history: (history ?? []).compactMap { point in
                guard let recordedAt = point.recordedAt, let date = Self.date(from: recordedAt) else { return nil }
                return HistoryPoint(id: date, pnl: point.totalPnl ?? 0, openPositions: point.openPositions ?? 0)
            },
            runtimeHealth: runtime?.health ?? "unknown", executionMode: execution?.mode ?? "live",
            walletBalance: walletSummary?.collateralBalance,
            recentDecisions: (recentDecisions ?? []).enumerated().map { index, item in
                DecisionSummary(
                    id: item.decisionId ?? "decision-\(index)", marketSlug: item.marketSlug ?? "",
                    status: item.status ?? "unknown", reason: item.reason, action: item.action,
                    decisionSource: item.decisionSource
                )
            },
            marketCatalog: (marketCatalog ?? []).enumerated().compactMap { _, item in
                guard let slug = item.slug else { return nil }
                return MarketSummary(id: slug, question: item.question ?? slug, yesPrice: item.yesPrice, noPrice: item.noPrice)
            }
        )
        snapshot.statusHeadline = runtime?.headline ?? ""
        snapshot.realizedPnl = pnlSummary?.realizedPnl
        snapshot.unrealizedPnl = pnlSummary?.unrealizedPnl
        snapshot.equity = walletSummary?.equity
        snapshot.loadoutComplete = runtime?.loadoutComplete ?? true
        snapshot.bootProgress = BootProgress(
            complete: runtime?.boot?.complete ?? runtime?.loadoutComplete ?? true,
            phase: runtime?.boot?.phase, progress: runtime?.boot?.progress
        )
        if let fatal = runtime?.fatal {
            snapshot.runtimeFatal = fatal.message ?? fatal.error_type
        }
        snapshot.equitySeries = (equitySeries ?? []).compactMap { point in
            guard let raw = point.recordedAt, let date = Self.date(from: raw) else { return nil }
            return EquityPoint(id: date, equity: point.equity, totalPnl: point.totalPnl)
        }
        snapshot.recentFills = (recentFills ?? []).compactMap { fill in
            guard let id = fill.fillId, let slug = fill.marketSlug else { return nil }
            let created = fill.createdAt.flatMap(Self.date(from:))
            return FillSummary(id: id, marketSlug: slug, outcome: fill.outcome, action: fill.action, fillPrice: fill.fillPrice, shares: fill.shares, createdAt: created)
        }
        snapshot.recentActivity = (recentActivity ?? []).enumerated().compactMap { index, row in
            guard let message = row.message, let level = row.level else { return nil }
            let ts = row.timestamp.flatMap(Self.date(from:))
            let id = row.timestamp ?? "activity-\(index)"
            return ActivityLogEntry(id: id + message, level: level, message: message, timestamp: ts)
        }
        snapshot.positionDetails = (openPositions ?? []).compactMap { pos in
            guard let slug = pos.marketSlug else { return nil }
            return PositionSummary(
                id: slug, question: pos.question ?? slug, outcome: pos.outcome, stake: pos.stake,
                currentPrice: pos.currentPrice, totalPnl: pos.totalPnl, unrealizedPnl: pos.unrealizedPnl,
                lane: pos.lane, status: pos.status, slPrice: pos.slPrice, tpPrice: pos.tpPrice
            )
        }
        if let funnel {
            snapshot.funnel = FunnelSummary(
                candidateCount: funnel.candidateCount ?? 0, tickCandidateCount: funnel.tickCandidateCount ?? 0,
                acceptedDecisionCount: funnel.acceptedDecisionCount ?? 0, rejectedDecisionCount: funnel.rejectedDecisionCount ?? 0,
                watchingDecisionCount: funnel.watchingDecisionCount ?? 0, holdCount: funnel.holdCount ?? 0,
                fastPositionCount: funnel.fastPositionCount ?? 0, longPositionCount: funnel.longPositionCount ?? 0,
                liveOpenExposure: funnel.liveOpenExposure
            )
        }
        if let healthDetail {
            snapshot.healthDetail = HealthDetail(
                pollHealth: healthDetail.pollHealth, tickInterval: healthDetail.tickInterval,
                lastTickSeconds: healthDetail.lastTickSeconds, gatewayStatus: healthDetail.gatewayStatus,
                localLlmBudget: healthDetail.localLlmBudget,
                pipeline: healthDetail.pipeline.map { item in
                    PipelineHealth(status: item.status, entryBlockedReason: item.entryBlockedReason,
                                   extractionAgeSeconds: item.extractionAgeSeconds, proposalAgeSeconds: item.proposalAgeSeconds,
                                   liveWorkerError: item.liveWorkerError, statisticsWorkerError: item.statisticsWorkerError,
                                   archiveError: item.archiveError, archivedDay: item.archivedDay)
                }
            )
        }
        if let failureAnalysis {
            snapshot.failureAnalysis = FailureAnalysisSummary(
                status: failureAnalysis.status, summary: failureAnalysis.summary,
                topFindings: failureAnalysis.topFindings ?? [], topCategories: failureAnalysis.topCategories ?? [],
                validationStatus: failureAnalysis.validationStatus,
                rcaAvailable: failureAnalysis.rcaAvailable ?? false
            )
        }
        if let reconciliation {
            snapshot.reconciliation = ReconciliationSummary(
                health: reconciliation.health ?? "UNRECONCILED",
                checkedAt: reconciliation.checkedAt,
                discrepancyCount: reconciliation.discrepancyCount ?? 0,
                artifacts: (reconciliation.artifacts ?? []).compactMap { item in
                    guard let incident = item.incidentId, let attempt = item.attempt,
                          let created = item.createdAt, let status = item.status, let path = item.localPath else { return nil }
                    return ReconciliationArtifactSummary(incidentId: incident, attempt: attempt, createdAt: created, status: status, localPath: path)
                }
            )
        }
        return snapshot
    }

    private static func date(from value: String) -> Date? {
        let fractional = ISO8601DateFormatter(); fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return fractional.date(from: value) ?? ISO8601DateFormatter().date(from: value)
    }
}

public protocol ControlProjectionSource: Sendable {
    func latestSnapshot() async throws -> ControlSnapshot?
}

public struct LocalPythonProjectionSource: ControlProjectionSource {
    public typealias Runner = @Sendable (_ executable: String, _ arguments: [String]) throws -> Data
    private let python: String; private let databasePath: String; private let run: Runner
    public init(python: String, databasePath: String, runner: @escaping Runner = Self.systemRunner) {
        self.python = python; self.databasePath = databasePath; self.run = runner
    }
    public func latestSnapshot() async throws -> ControlSnapshot? {
        let data = try run(python, ["-m", "ops.snapshot", "--db", databasePath])
        return try JSONDecoder().decode(ReducedControlProjection.self, from: data).controlSnapshot()
    }
    public static let projectionTimeoutSeconds: TimeInterval = 30

    public static let systemRunner: Runner = { executable, arguments in
        let process = Process(); process.executableURL = URL(fileURLWithPath: executable); process.arguments = arguments
        let output = Pipe(); let err = Pipe(); process.standardOutput = output; process.standardError = err
        let outHandle = output.fileHandleForReading
        let errHandle = err.fileHandleForReading
        var outData = Data()
        var errData = Data()
        let reads = DispatchGroup()
        reads.enter()
        DispatchQueue.global(qos: .userInitiated).async {
            outData = outHandle.readDataToEndOfFile()
            reads.leave()
        }
        reads.enter()
        DispatchQueue.global(qos: .userInitiated).async {
            errData = errHandle.readDataToEndOfFile()
            reads.leave()
        }
        let exit = DispatchGroup()
        exit.enter()
        process.terminationHandler = { _ in
            exit.leave()
        }
        try process.run()
        try? output.fileHandleForWriting.close()
        try? err.fileHandleForWriting.close()

        if exit.wait(timeout: .now() + projectionTimeoutSeconds) == .timedOut {
            process.terminate()
            if exit.wait(timeout: .now() + 2) == .timedOut {
                let pid = process.processIdentifier
                if pid > 0 { kill(pid, SIGKILL) }
            }
            try? outHandle.close()
            try? errHandle.close()
            _ = reads.wait(timeout: .now() + 2)
            FileHandle.standardError.write(
                Data("cloudkit-relay: python projection timed out after \(Int(projectionTimeoutSeconds))s\n".utf8)
            )
            throw LocalIngressError.processTimedOut
        }
        reads.wait()
        let stderr = String(data: errData, encoding: .utf8) ?? ""
        guard process.terminationStatus == 0 else {
            if !stderr.isEmpty { FileHandle.standardError.write(Data("cloudkit-relay python: \(stderr)\n".utf8)) }
            throw LocalIngressError.processFailed(process.terminationStatus)
        }
        return outData
    }
}

public actor MacCloudKitRelay {
    private let cloud: any ControlPlaneCloudTransport
    private let source: any ControlProjectionSource
    private let ingress: any RuntimeCommandIngress
    private var lastPublishedAt: Date?
    private var loggedEmptySource = false
    private var loggedPublishSuccess = false
    public init(cloud: any ControlPlaneCloudTransport, source: any ControlProjectionSource, ingress: any RuntimeCommandIngress) {
        self.cloud = cloud; self.source = source; self.ingress = ingress
    }
    public func forwardCommandsOnce() async throws { try await cloud.forwardPendingCommands(to: ingress) }
    @discardableResult public func publishLatestOnce() async throws -> Bool {
        guard let snapshot = try await source.latestSnapshot() else {
            if !loggedEmptySource {
                FileHandle.standardError.write(Data("cloudkit-relay: python returned no snapshot\n".utf8))
                loggedEmptySource = true
            }
            return false
        }
        guard snapshot.generatedAt != lastPublishedAt else { return false }
        try CloudKitSnapshotContract.verifyPayloadRoundTrip(snapshot)
        try await cloud.publish(snapshot)
        do {
            try CloudKitSnapshotContract.verifyTransportReadBack(
                published: snapshot,
                readBack: try await cloud.readPublishedSnapshot()
            )
        } catch let violation as CloudKitContractViolation {
            FileHandle.standardError.write(Data("cloudkit-relay: CONTRACT VIOLATION \(violation.localizedDescription)\n".utf8))
            throw violation
        }
        lastPublishedAt = snapshot.generatedAt
        if !loggedPublishSuccess {
            FileHandle.standardError.write(Data("cloudkit-relay: published ControlSnapshot/latest to CloudKit\n".utf8))
            loggedPublishSuccess = true
        }
        FileHandle.standardError.write(
            Data("cloudkit-relay: read-back OK generatedAt=\(snapshot.generatedAt) activity=\(snapshot.recentActivity.count)\n".utf8)
        )
        return true
    }
    public func run(pollInterval: TimeInterval = 2) async {
        while !Task.isCancelled {
            // Publish first: iPhone data must not block behind command forwarding or SQLite stalls.
            do { try await publishLatestOnce() }
            catch { FileHandle.standardError.write(Data("cloudkit-relay publish: \(error)\n".utf8)) }
            do { try await forwardCommandsOnce() }
            catch { FileHandle.standardError.write(Data("cloudkit-relay forward: \(error)\n".utf8)) }
            try? await Task.sleep(for: .seconds(pollInterval))
        }
    }
}
#endif
