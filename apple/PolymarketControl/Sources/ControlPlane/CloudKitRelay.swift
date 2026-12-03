import CloudKit
import Foundation

public protocol ControlPlaneCloudTransport: Sendable {
    func publish(_ snapshot: ControlSnapshot) async throws
    func forwardPendingCommands(to ingress: any RuntimeCommandIngress) async throws
    func ensureSnapshotSubscription() async throws
    /// Returns the snapshot a phone would fetch after the latest publish (used for contract verification).
    func readPublishedSnapshot() async throws -> ControlSnapshot?
}

public actor CloudKitRelay: CommandRelay, ControlPlaneCloudTransport {
    private let database: CKDatabase
    public init(container: CKContainer = CKContainer(identifier: CloudKitControlContract.containerIdentifier)) {
        database = container.privateCloudDatabase
    }

    public func submit(_ command: RemoteCommand) async throws {
        guard command.authenticated, !command.isExpired else { throw RelayError.unconfirmedOrExpired }
        let record = CKRecord(recordType: CloudKitControlContract.commandRecordType, recordID: .init(recordName: command.id))
        record[CloudKitControlContract.actionKey] = command.action.rawValue as CKRecordValue
        record[CloudKitControlContract.payloadKey] = try JSONEncoder().encode(command.payload) as CKRecordValue
        record[CloudKitControlContract.createdAtKey] = command.createdAt as CKRecordValue
        record[CloudKitControlContract.expiresAtKey] = command.expiresAt as CKRecordValue
        record[CloudKitControlContract.authenticatedKey] = 1 as CKRecordValue
        _ = try await database.save(record)
    }

    public func latestSnapshot() async throws -> ControlSnapshot? {
        let recordID = CKRecord.ID(recordName: CloudKitControlContract.snapshotRecordName)
        do {
            let record = try await database.record(for: recordID)
            guard record[CloudKitControlContract.payloadKey] != nil else {
                throw SnapshotFetchError.missingPayload
            }
            do {
                return try ControlSnapshotPayload.decode(record[CloudKitControlContract.payloadKey])
            } catch {
                throw SnapshotFetchError.decodeFailed(error.localizedDescription)
            }
        } catch let error as CKError where error.code == .unknownItem {
            return nil
        }
    }

    public func readPublishedSnapshot() async throws -> ControlSnapshot? {
        try await latestSnapshot()
    }

    public func ensureSnapshotSubscription() async throws {
        if UserDefaults.standard.bool(forKey: Self.subscriptionRegisteredKey) { return }
        let subscription = CKQuerySubscription(
            recordType: CloudKitControlContract.snapshotRecordType,
            predicate: NSPredicate(value: true),
            subscriptionID: CloudKitControlContract.snapshotSubscriptionID,
            options: [.firesOnRecordUpdate, .firesOnRecordCreation]
        )
        let info = CKSubscription.NotificationInfo()
        info.shouldSendContentAvailable = true
        subscription.notificationInfo = info
        do {
            _ = try await database.save(subscription)
            UserDefaults.standard.set(true, forKey: Self.subscriptionRegisteredKey)
        } catch let error as CKError where error.code == .serverRejectedRequest {
            _ = error
            // Subscription already exists for this account — treat as success.
            UserDefaults.standard.set(true, forKey: Self.subscriptionRegisteredKey)
        }
    }

    private static let subscriptionRegisteredKey = "CloudKitControlContract.snapshotSubscriptionRegistered"

    public func forwardPendingCommands(to ingress: any RuntimeCommandIngress) async throws {
        let predicate = NSPredicate(format: "expiresAt > %@", Date() as NSDate)
        let query = CKQuery(recordType: CloudKitControlContract.commandRecordType, predicate: predicate)
        let (matches, _) = try await database.records(matching: query)
        for (_, result) in matches {
            guard case .success(let record) = result else { continue }
            let id = record.recordID.recordName
            guard let actionRaw = record[CloudKitControlContract.actionKey] as? String,
                  let action = ControlAction(rawValue: actionRaw),
                  let created = record[CloudKitControlContract.createdAtKey] as? Date,
                  let expiry = record[CloudKitControlContract.expiresAtKey] as? Date,
                  let payload = try decodeCommandPayload(record[CloudKitControlContract.payloadKey]) else { continue }
            let command = RemoteCommand(
                id: id, action: action, payload: payload, now: created,
                expiresAt: expiry,
                authenticated: ControlRecordValue.isAuthenticatedFlag(record[CloudKitControlContract.authenticatedKey])
            )
            guard !command.isExpired else { continue }
            try await ingress.deliver(command)
        }
    }

    public func publish(_ snapshot: ControlSnapshot) async throws {
        let recordID = CKRecord.ID(recordName: CloudKitControlContract.snapshotRecordName)
        let record: CKRecord
        do {
            record = try await database.record(for: recordID)
        } catch let error as CKError where error.code == .unknownItem {
            record = CKRecord(recordType: CloudKitControlContract.snapshotRecordType, recordID: recordID)
        }
        record[CloudKitControlContract.generatedAtKey] = snapshot.generatedAt as CKRecordValue
        record[CloudKitControlContract.payloadKey] = try ControlSnapshotPayload.encode(snapshot) as CKRecordValue
        _ = try await database.save(record)
    }

    private func decodeCommandPayload(_ value: CKRecordValue?) throws -> [String: String]? {
        let data: Data
        if let bytes = value as? Data { data = bytes }
        else if let text = value as? String, let encoded = text.data(using: .utf8) { data = encoded }
        else { return nil }
        return try JSONDecoder().decode([String: String].self, from: data)
    }
}

public enum RelayError: Error { case unconfirmedOrExpired }

public enum SnapshotFetchError: Error, LocalizedError {
    case missingPayload
    case decodeFailed(String)

    public var errorDescription: String? {
        switch self {
        case .missingPayload:
            return "CloudKit record exists but payload field is empty."
        case .decodeFailed(let detail):
            return "CloudKit snapshot could not be decoded: \(detail)"
        }
    }
}
