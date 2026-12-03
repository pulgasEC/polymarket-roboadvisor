#if os(macOS)
import Foundation

/// Concrete macOS bridge. It launches only the credential-free Python ingress,
/// which writes the same durable SQLite command row consumed by the runtime.
public struct LocalPythonSQLiteIngress: RuntimeCommandIngress {
    public typealias Runner = @Sendable (_ executable: String, _ arguments: [String]) throws -> Data
    private let python: String
    private let databasePath: String
    private let run: Runner

    public init(python: String, databasePath: String, runner: @escaping Runner = Self.systemRunner) {
        self.python = python; self.databasePath = databasePath; self.run = runner
    }

    public func deliver(_ command: RemoteCommand) async throws {
        guard command.authenticated, !command.isExpired else { throw RelayError.unconfirmedOrExpired }
        let payload = try String(data: JSONEncoder().encode(command.payload), encoding: .utf8) ?? "{}"
        let data = try run(python, ["-m", "ops.commands", "--db", databasePath,
            "--external-id", command.id, "--action", command.action.rawValue, "--payload-json", payload, "--confirmed"])
        guard let result = try JSONSerialization.jsonObject(with: data) as? [String: Any], result["command_id"] != nil else {
            throw LocalIngressError.invalidResponse
        }
    }

    public static let systemRunner: Runner = { executable, arguments in
        let process = Process(); process.executableURL = URL(fileURLWithPath: executable); process.arguments = arguments
        let output = Pipe(); let err = Pipe(); process.standardOutput = output; process.standardError = err
        try process.run(); process.waitUntilExit()
        let stderr = String(data: err.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
        guard process.terminationStatus == 0 else {
            if !stderr.isEmpty { FileHandle.standardError.write(Data("cloudkit-relay python: \(stderr)\n".utf8)) }
            throw LocalIngressError.processFailed(process.terminationStatus)
        }
        return output.fileHandleForReading.readDataToEndOfFile()
    }
}

public enum LocalIngressError: Error { case invalidResponse, processFailed(Int32), processTimedOut }
#endif
