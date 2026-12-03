import Foundation

public enum ControlAction: String, Codable, CaseIterable, Sendable {
    case pause, resume, tick, watchAdd, watchRemove, forceClose, requestRca

    public var requiresConfirmation: Bool { self != .tick }
    public var requiresTypedSlug: Bool { self == .forceClose }
    public var label: String {
        switch self {
        case .pause: "Pause"
        case .resume: "Resume"
        case .tick: "Tick"
        case .watchAdd: "Watch Add"
        case .watchRemove: "Watch Remove"
        case .forceClose: "Force Close"
        case .requestRca: "Failure RCA"
        }
    }
}

public enum AppDestination: String, CaseIterable, Identifiable, Sendable {
    case home, positions, markets, funnel, activity
    public var id: String { rawValue }
    public var title: String {
        switch self {
        case .home: "Home"
        case .positions: "Positions"
        case .markets: "Markets"
        case .funnel: "Funnel"
        case .activity: "Activity"
        }
    }
    public var icon: String {
        switch self {
        case .home: "house.fill"
        case .positions: "chart.bar.xaxis"
        case .markets: "magnifyingglass"
        case .funnel: "funnel.fill"
        case .activity: "bell.fill"
        }
    }
}

public struct RemoteCommand: Codable, Identifiable, Sendable {
    public let id: String
    public let action: ControlAction
    public let payload: [String: String]
    public let createdAt: Date
    public let expiresAt: Date
    public let authenticated: Bool

    public init(
        id: String = UUID().uuidString,
        action: ControlAction,
        payload: [String: String] = [:],
        now: Date = .now,
        expiresAt: Date? = nil,
        authenticated: Bool
    ) {
        self.id = id
        self.action = action
        self.payload = payload
        self.createdAt = now
        self.expiresAt = expiresAt ?? now.addingTimeInterval(5 * 60)
        self.authenticated = authenticated
    }
    public var isExpired: Bool { expiresAt <= .now }
}

public enum CloudKitControlContract {
    public static let containerIdentifier = "iCloud.com.andresmanrique.polymarketbot"
    public static let snapshotRecordType = "ControlSnapshot"
    public static let snapshotRecordName = "latest"
    public static let commandRecordType = "RemoteCommand"
    public static let payloadKey = "payload"
    /// Bump only when the CloudKit `payload` JSON shape breaks backward compatibility.
    public static let payloadSchemaVersion = 2
    public static let generatedAtKey = "generatedAt"
    public static let actionKey = "action"
    public static let createdAtKey = "createdAt"
    public static let expiresAtKey = "expiresAt"
    public static let authenticatedKey = "authenticated"
    public static let snapshotSubscriptionID = "control-snapshot-changes"
}

enum ControlRecordValue {
    static func isAuthenticatedFlag(_ value: Any?) -> Bool {
        switch value {
        case let number as Int: return number == 1
        case let number as Int64: return number == 1
        case let number as NSNumber: return number.intValue == 1
        case let flag as Bool: return flag
        default: return false
        }
    }
}

enum ControlSnapshotPayload {
    /// Sole codec for CloudKit `payload` and iPhone offline cache. See `docs/cloudkit-control-contract.md`.
    static func decode(_ value: Any?) throws -> ControlSnapshot? {
        let data: Data
        if let bytes = value as? Data {
            data = bytes
        } else if let text = value as? String, let encoded = text.data(using: .utf8) {
            data = encoded
        } else {
            return nil
        }
        return try jsonDecoder().decode(ControlSnapshot.self, from: data)
    }

    static func encode(_ snapshot: ControlSnapshot) throws -> Data {
        try jsonEncoder().encode(snapshot)
    }

    private static func jsonEncoder() -> JSONEncoder {
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        return encoder
    }

    private static func jsonDecoder() -> JSONDecoder {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        return decoder
    }
}

public struct EquityPoint: Codable, Identifiable, Sendable {
    public let id: Date
    public let equity: Double?
    public let totalPnl: Double?
    enum CodingKeys: String, CodingKey { case id = "recorded_at", equity, totalPnl = "total_pnl" }
    public init(id: Date, equity: Double?, totalPnl: Double?) {
        self.id = id; self.equity = equity; self.totalPnl = totalPnl
    }
    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        let raw = try c.decode(String.self, forKey: .id)
        id = ControlSnapshot.isoDate(raw) ?? .distantPast
        equity = try c.decodeIfPresent(Double.self, forKey: .equity)
        totalPnl = try c.decodeIfPresent(Double.self, forKey: .totalPnl)
    }
}

public struct ActivityLogEntry: Codable, Identifiable, Sendable {
    public let id: String
    public let level: String
    public let message: String
    public let timestamp: Date?
    enum CodingKeys: String, CodingKey { case level, message, timestamp }
    public init(id: String, level: String, message: String, timestamp: Date?) {
        self.id = id; self.level = level; self.message = message; self.timestamp = timestamp
    }
    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        level = try c.decode(String.self, forKey: .level)
        message = try c.decode(String.self, forKey: .message)
        if let raw = try c.decodeIfPresent(String.self, forKey: .timestamp) {
            timestamp = ControlSnapshot.isoDate(raw)
            id = raw + message
        } else {
            timestamp = nil
            id = message
        }
    }
}

public struct FillSummary: Codable, Identifiable, Sendable {
    public let id: String
    public let marketSlug: String
    public let outcome: String?
    public let action: String?
    public let fillPrice: Double?
    public let shares: Double?
    public let createdAt: Date?
    enum CodingKeys: String, CodingKey {
        case id = "fill_id", marketSlug = "market_slug", outcome, action
        case fillPrice = "fill_price", shares, createdAt = "created_at"
    }
    public init(id: String, marketSlug: String, outcome: String?, action: String?, fillPrice: Double?, shares: Double?, createdAt: Date?) {
        self.id = id; self.marketSlug = marketSlug; self.outcome = outcome; self.action = action
        self.fillPrice = fillPrice; self.shares = shares; self.createdAt = createdAt
    }
    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        marketSlug = try c.decode(String.self, forKey: .marketSlug)
        outcome = try c.decodeIfPresent(String.self, forKey: .outcome)
        action = try c.decodeIfPresent(String.self, forKey: .action)
        fillPrice = try c.decodeIfPresent(Double.self, forKey: .fillPrice)
        shares = try c.decodeIfPresent(Double.self, forKey: .shares)
        if let raw = try c.decodeIfPresent(String.self, forKey: .createdAt) {
            createdAt = ControlSnapshot.isoDate(raw)
        } else { createdAt = nil }
    }
}

public struct PositionSummary: Codable, Identifiable, Sendable {
    public let id: String
    public let question: String
    public let outcome: String?
    public let stake: Double?
    public let currentPrice: Double?
    public let totalPnl: Double?
    public let unrealizedPnl: Double?
    public let lane: String?
    public let status: String?
    public let slPrice: Double?
    public let tpPrice: Double?
    enum CodingKeys: String, CodingKey {
        case id = "market_slug", question, outcome, stake
        case currentPrice = "current_price", totalPnl = "total_pnl"
        case unrealizedPnl = "unrealized_pnl", lane, status
        case slPrice = "sl_price", tpPrice = "tp_price"
    }
    public init(id: String, question: String, outcome: String?, stake: Double?, currentPrice: Double?, totalPnl: Double?, unrealizedPnl: Double?, lane: String?, status: String?, slPrice: Double? = nil, tpPrice: Double? = nil) {
        self.id = id; self.question = question; self.outcome = outcome; self.stake = stake
        self.currentPrice = currentPrice; self.totalPnl = totalPnl; self.unrealizedPnl = unrealizedPnl
        self.lane = lane; self.status = status
        self.slPrice = slPrice; self.tpPrice = tpPrice
    }
}

public struct FunnelSummary: Codable, Sendable {
    public var candidateCount: Int = 0
    public var tickCandidateCount: Int = 0
    public var acceptedDecisionCount: Int = 0
    public var rejectedDecisionCount: Int = 0
    public var watchingDecisionCount: Int = 0
    public var holdCount: Int = 0
    public var fastPositionCount: Int = 0
    public var longPositionCount: Int = 0
    public var liveOpenExposure: Double?
    enum CodingKeys: String, CodingKey {
        case candidateCount = "candidate_count", tickCandidateCount = "tick_candidate_count"
        case acceptedDecisionCount = "accepted_decision_count", rejectedDecisionCount = "rejected_decision_count"
        case watchingDecisionCount = "watching_decision_count", holdCount = "hold_count"
        case fastPositionCount = "fast_position_count", longPositionCount = "long_position_count"
        case liveOpenExposure = "live_open_exposure"
    }
    public init(candidateCount: Int = 0, tickCandidateCount: Int = 0, acceptedDecisionCount: Int = 0, rejectedDecisionCount: Int = 0, watchingDecisionCount: Int = 0, holdCount: Int = 0, fastPositionCount: Int = 0, longPositionCount: Int = 0, liveOpenExposure: Double? = nil) {
        self.candidateCount = candidateCount; self.tickCandidateCount = tickCandidateCount
        self.acceptedDecisionCount = acceptedDecisionCount; self.rejectedDecisionCount = rejectedDecisionCount
        self.watchingDecisionCount = watchingDecisionCount; self.holdCount = holdCount
        self.fastPositionCount = fastPositionCount; self.longPositionCount = longPositionCount
        self.liveOpenExposure = liveOpenExposure
    }
}

public struct HealthDetail: Codable, Sendable {
    public var pollHealth: String?
    public var tickInterval: Double?
    public var lastTickSeconds: Double?
    public var gatewayStatus: String?
    public var localLlmBudget: String?
    public var pipeline: PipelineHealth?
    enum CodingKeys: String, CodingKey {
        case pollHealth = "poll_health", tickInterval = "tick_interval"
        case lastTickSeconds = "last_tick_seconds", gatewayStatus = "gateway_status"
        case localLlmBudget = "local_llm_budget", pipeline
    }
    public init(pollHealth: String? = nil, tickInterval: Double? = nil, lastTickSeconds: Double? = nil, gatewayStatus: String? = nil, localLlmBudget: String? = nil, pipeline: PipelineHealth? = nil) {
        self.pollHealth = pollHealth; self.tickInterval = tickInterval; self.lastTickSeconds = lastTickSeconds
        self.gatewayStatus = gatewayStatus; self.localLlmBudget = localLlmBudget
        self.pipeline = pipeline
    }
}

public struct PipelineHealth: Codable, Sendable {
    public var status: String?
    public var entryBlockedReason: String?
    public var extractionAgeSeconds: Double?
    public var proposalAgeSeconds: Double?
    public var liveWorkerError: String?
    public var statisticsWorkerError: String?
    public var archiveError: String?
    public var archivedDay: String?
    enum CodingKeys: String, CodingKey {
        case status, entryBlockedReason = "entry_blocked_reason"
        case extractionAgeSeconds = "extraction_age_seconds", proposalAgeSeconds = "proposal_age_seconds"
        case liveWorkerError = "live_worker_error", statisticsWorkerError = "statistics_worker_error"
        case archiveError = "archive_error", archivedDay = "archived_day"
    }
}

public struct FailureAnalysisSummary: Codable, Sendable {
    public var status: String?
    public var summary: String?
    public var topFindings: [String] = []
    public var topCategories: [String] = []
    public var validationStatus: String?
    public var rcaAvailable: Bool = false
    enum CodingKeys: String, CodingKey {
        case status = "failure_analysis_status", summary = "failure_analysis_summary"
        case topFindings = "failure_analysis_top_findings", topCategories = "failure_analysis_top_categories"
        case validationStatus = "failure_analysis_validation_status"
        case rcaAvailable = "failure_analysis_rca_available"
    }
    public init(status: String? = nil, summary: String? = nil, topFindings: [String] = [], topCategories: [String] = [], validationStatus: String? = nil, rcaAvailable: Bool = false) {
        self.status = status; self.summary = summary; self.topFindings = topFindings
        self.topCategories = topCategories; self.validationStatus = validationStatus
        self.rcaAvailable = rcaAvailable
    }
}

public struct ReconciliationArtifactSummary: Codable, Sendable {
    public var incidentId: String
    public var attempt: Int
    public var createdAt: String
    public var status: String
    public var localPath: String
    enum CodingKeys: String, CodingKey {
        case incidentId = "incident_id", attempt, createdAt = "created_at", status, localPath = "local_path"
    }
    public init(incidentId: String, attempt: Int, createdAt: String, status: String, localPath: String) {
        self.incidentId = incidentId; self.attempt = attempt; self.createdAt = createdAt
        self.status = status; self.localPath = localPath
    }
}

public struct ReconciliationSummary: Codable, Sendable {
    public var health: String = "UNRECONCILED"
    public var checkedAt: String?
    public var discrepancyCount: Int = 0
    public var artifacts: [ReconciliationArtifactSummary] = []
    enum CodingKeys: String, CodingKey {
        case health = "accounting_health", checkedAt = "accounting_checked_at"
        case discrepancyCount = "accounting_discrepancy_count", artifacts = "reconciliation_artifacts"
    }
}

public struct BootProgress: Codable, Sendable {
    public var complete: Bool = false
    public var phase: String?
    public var progress: Double?
    public init(complete: Bool = false, phase: String? = nil, progress: Double? = nil) {
        self.complete = complete; self.phase = phase; self.progress = progress
    }
}

public struct ControlSnapshot: Codable, Sendable {
    public var executionPaused: Bool
    public var generatedAt: Date
    public var isStale: Bool
    public var openPositions: Int
    public var pnl: Double
    public var watchedMarkets: [String]
    public var terminalOutcome: String?
    public var history: [HistoryPoint] = []
    public var runtimeHealth: String = "unknown"
    public var executionMode: String = "live"
    public var walletBalance: Double?
    public var recentDecisions: [DecisionSummary] = []
    public var marketCatalog: [MarketSummary] = []
    public var statusHeadline: String = ""
    public var realizedPnl: Double?
    public var unrealizedPnl: Double?
    public var equity: Double?
    public var equitySeries: [EquityPoint] = []
    public var recentFills: [FillSummary] = []
    public var recentActivity: [ActivityLogEntry] = []
    public var positionDetails: [PositionSummary] = []
    public var funnel: FunnelSummary?
    public var healthDetail: HealthDetail?
    public var failureAnalysis: FailureAnalysisSummary?
    public var reconciliation: ReconciliationSummary? = nil
    public var runtimeFatal: String?
    public var bootProgress: BootProgress?
    public var loadoutComplete: Bool = true

    public init(
        executionPaused: Bool, generatedAt: Date, isStale: Bool = false,
        openPositions: Int, pnl: Double, watchedMarkets: [String],
        terminalOutcome: String? = nil, history: [HistoryPoint] = [],
        runtimeHealth: String = "unknown", executionMode: String = "live",
        walletBalance: Double? = nil, recentDecisions: [DecisionSummary] = [],
        marketCatalog: [MarketSummary] = []
    ) {
        self.executionPaused = executionPaused; self.generatedAt = generatedAt
        self.isStale = isStale; self.openPositions = openPositions; self.pnl = pnl
        self.watchedMarkets = watchedMarkets; self.terminalOutcome = terminalOutcome
        self.history = history; self.runtimeHealth = runtimeHealth
        self.executionMode = executionMode; self.walletBalance = walletBalance
        self.recentDecisions = recentDecisions; self.marketCatalog = marketCatalog
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        executionPaused = try c.decode(Bool.self, forKey: .executionPaused)
        generatedAt = try c.decode(Date.self, forKey: .generatedAt)
        isStale = try c.decodeIfPresent(Bool.self, forKey: .isStale) ?? false
        openPositions = try c.decode(Int.self, forKey: .openPositions)
        pnl = try c.decode(Double.self, forKey: .pnl)
        watchedMarkets = try c.decodeIfPresent([String].self, forKey: .watchedMarkets) ?? []
        terminalOutcome = try c.decodeIfPresent(String.self, forKey: .terminalOutcome)
        history = try c.decodeIfPresent([HistoryPoint].self, forKey: .history) ?? []
        runtimeHealth = try c.decodeIfPresent(String.self, forKey: .runtimeHealth) ?? "unknown"
        executionMode = try c.decodeIfPresent(String.self, forKey: .executionMode) ?? "live"
        walletBalance = try c.decodeIfPresent(Double.self, forKey: .walletBalance)
        recentDecisions = try c.decodeIfPresent([DecisionSummary].self, forKey: .recentDecisions) ?? []
        marketCatalog = try c.decodeIfPresent([MarketSummary].self, forKey: .marketCatalog) ?? []
        statusHeadline = try c.decodeIfPresent(String.self, forKey: .statusHeadline) ?? ""
        realizedPnl = try c.decodeIfPresent(Double.self, forKey: .realizedPnl)
        unrealizedPnl = try c.decodeIfPresent(Double.self, forKey: .unrealizedPnl)
        equity = try c.decodeIfPresent(Double.self, forKey: .equity)
        equitySeries = try c.decodeIfPresent([EquityPoint].self, forKey: .equitySeries) ?? []
        recentFills = try c.decodeIfPresent([FillSummary].self, forKey: .recentFills) ?? []
        recentActivity = try c.decodeIfPresent([ActivityLogEntry].self, forKey: .recentActivity) ?? []
        positionDetails = try c.decodeIfPresent([PositionSummary].self, forKey: .positionDetails) ?? []
        funnel = try c.decodeIfPresent(FunnelSummary.self, forKey: .funnel)
        healthDetail = try c.decodeIfPresent(HealthDetail.self, forKey: .healthDetail)
        failureAnalysis = try c.decodeIfPresent(FailureAnalysisSummary.self, forKey: .failureAnalysis)
        reconciliation = try c.decodeIfPresent(ReconciliationSummary.self, forKey: .reconciliation)
        runtimeFatal = try c.decodeIfPresent(String.self, forKey: .runtimeFatal)
        bootProgress = try c.decodeIfPresent(BootProgress.self, forKey: .bootProgress)
        loadoutComplete = try c.decodeIfPresent(Bool.self, forKey: .loadoutComplete) ?? true
    }

    enum CodingKeys: String, CodingKey {
        case executionPaused, generatedAt, isStale, openPositions, pnl, watchedMarkets
        case terminalOutcome, history, runtimeHealth, executionMode, walletBalance
        case recentDecisions, marketCatalog, statusHeadline, realizedPnl, unrealizedPnl, equity
        case equitySeries, recentFills, recentActivity, positionDetails, funnel, healthDetail, failureAnalysis, reconciliation
        case runtimeFatal, bootProgress, loadoutComplete
    }

    static func isoDate(_ value: String) -> Date? {
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return fractional.date(from: value) ?? ISO8601DateFormatter().date(from: value)
    }
}

public struct DecisionSummary: Codable, Identifiable, Sendable {
    public let id: String
    public let marketSlug: String
    public let status: String
    public let reason: String?
    public let action: String?
    public let decisionSource: String?

    enum CodingKeys: String, CodingKey {
        case id = "decision_id", legacyId = "id", marketSlug = "market_slug", status, decision, reason, action
        case decisionSource = "decision_source"
    }

    public init(id: String, marketSlug: String, status: String, reason: String? = nil, action: String? = nil, decisionSource: String? = nil) {
        self.id = id; self.marketSlug = marketSlug; self.status = status
        self.reason = reason; self.action = action; self.decisionSource = decisionSource
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        marketSlug = try c.decodeIfPresent(String.self, forKey: .marketSlug) ?? ""
        let s = try c.decodeIfPresent(String.self, forKey: .status)
        let d = try c.decodeIfPresent(String.self, forKey: .decision)
        status = s ?? d ?? "unknown"
        reason = try c.decodeIfPresent(String.self, forKey: .reason)
        action = try c.decodeIfPresent(String.self, forKey: .action)
        decisionSource = try c.decodeIfPresent(String.self, forKey: .decisionSource)
        let primaryId = try c.decodeIfPresent(String.self, forKey: .id)
        let altId = try c.decodeIfPresent(String.self, forKey: .legacyId)
        if let chosenId = primaryId ?? altId, !chosenId.isEmpty {
            id = chosenId
        } else {
            id = marketSlug.isEmpty ? UUID().uuidString : marketSlug
        }
    }

    public func encode(to encoder: any Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(id, forKey: .id)
        try c.encode(marketSlug, forKey: .marketSlug)
        try c.encode(status, forKey: .status)
        try c.encodeIfPresent(reason, forKey: .reason)
        try c.encodeIfPresent(action, forKey: .action)
        try c.encodeIfPresent(decisionSource, forKey: .decisionSource)
    }
}

public struct MarketSummary: Codable, Identifiable, Sendable {
    public let id: String
    public let question: String
    public let yesPrice: Double?
    public let noPrice: Double?
}

public struct HistoryPoint: Codable, Identifiable, Sendable {
    public let id: Date
    public let pnl: Double
    public let openPositions: Int
}

public protocol CommandRelay: Sendable {
    func submit(_ command: RemoteCommand) async throws
    func latestSnapshot() async throws -> ControlSnapshot?
    func ensureSnapshotSubscription() async throws
}

public protocol RuntimeCommandIngress: Sendable {
    func deliver(_ command: RemoteCommand) async throws
}
