import AppKit
import CloudKit
import Darwin
import Foundation

final class RelayApplicationDelegate: NSObject, NSApplicationDelegate {
    private var task: Task<Void, Never>?

    func applicationDidFinishLaunching(_ notification: Notification) {
        let environment = ProcessInfo.processInfo.environment
        let repo = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let logDir = repo.appendingPathComponent("logs")
        try? FileManager.default.createDirectory(at: logDir, withIntermediateDirectories: true)
        let errPath = logDir.appendingPathComponent("cloudkit-relay.err").path
        errPath.withCString { cstr in
            _ = freopen(cstr, "a+", stderr)
        }
        let python = environment["POLYMARKET_PYTHON"] ?? repo.appendingPathComponent(".venv/bin/python").path
        let defaultDatabase = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/polymarket-bot/.polymarket_bot.dynamic.sqlite3")
        let databasePath = environment["POLYMARKET_DB_PATH"] ?? defaultDatabase.path
        FileHandle.standardError.write(Data("cloudkit-relay python=\(python) db=\(databasePath)\n".utf8))
        guard FileManager.default.isExecutableFile(atPath: python) else {
            FileHandle.standardError.write(Data("cloudkit-relay: python is missing; POLYMARKET_PYTHON must be the repo .venv python\n".utf8))
            return
        }
        guard FileManager.default.fileExists(atPath: databasePath) else {
            FileHandle.standardError.write(Data("cloudkit-relay: sqlite file is missing; the headless bot is not writing this path\n".utf8))
            return
        }
        task = Task {
            let container = CKContainer(identifier: CloudKitControlContract.containerIdentifier)
            while !Task.isCancelled {
                do {
                    let status = try await container.accountStatus()
                    guard status == .available else {
                        FileHandle.standardError.write(Data("cloudkit-relay: iCloud unavailable (status=\(status.rawValue)); retrying\n".utf8))
                        try? await Task.sleep(for: .seconds(5))
                        continue
                    }
                    let userID = try await container.userRecordID()
                    FileHandle.standardError.write(Data("cloudkit-relay: iCloud userRecordID=\(userID.recordName) (iPhone must use the same Apple ID)\n".utf8))
                    let source = LocalPythonProjectionSource(python: python, databasePath: databasePath)
                    let ingress = LocalPythonSQLiteIngress(python: python, databasePath: databasePath)
                    let relay = MacCloudKitRelay(cloud: CloudKitRelay(), source: source, ingress: ingress)
                    await relay.run(pollInterval: 2)
                } catch {
                    FileHandle.standardError.write(Data("cloudkit-relay: iCloud account check failed: \(error); retrying\n".utf8))
                    try? await Task.sleep(for: .seconds(5))
                }
            }
        }
    }

    func applicationWillTerminate(_ notification: Notification) { task?.cancel() }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = RelayApplicationDelegate()
app.delegate = delegate
app.run()
