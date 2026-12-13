// Orca CLI로 새 에이전트용 Antigravity 계정을 조회하고 전환하는 경계

import Darwin
import Foundation

/// The installed Orca account list, limited to what this app switches.
///
/// Orca's `selectedAccountId` chooses the account new agents use. It is not
/// the same thing as the login `agy` currently shows, so the app never
/// touches Orca credentials or the Keychain: every operation is an `orca`
/// subprocess, and the switch holds Claude Swap's Antigravity lock for the
/// same restore marker the Python side respects.
struct OrcaAccounts {
    struct Account: Decodable, Equatable {
        let id: String
        let email: String?

        func matches(email: String) -> Bool {
            guard let own = self.email, !email.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return false }
            return own.trimmingCharacters(in: .whitespacesAndNewlines)
                .caseInsensitiveCompare(
                    email.trimmingCharacters(in: .whitespacesAndNewlines)
                ) == .orderedSame
        }
    }

    struct Snapshot: Decodable, Equatable {
        let selectedAccountId: String?
        let accounts: [Account]
    }

    enum Failure: LocalizedError, Equatable {
        case commandFailed
        case invalidResponse
        case accountNotFound
        case ambiguousAccount
        case confirmationMismatch
        case lockUnavailable
        case restorePending

        var errorDescription: String? {
            switch self {
            case .commandFailed:
                return "Orca did not respond. Try again."
            case .invalidResponse:
                return "Orca returned an unexpected account list."
            case .accountNotFound:
                return "That Antigravity account is not available in Orca."
            case .ambiguousAccount:
                return "More than one Orca account uses this email. Switch it in Orca instead."
            case .confirmationMismatch:
                return "Orca did not confirm the account switch. Try again."
            case .lockUnavailable:
                return "Another Antigravity account change is in progress. Try again."
            case .restorePending:
                return "Claude Swap is restoring an Antigravity login. Try again after it finishes."
            }
        }
    }

    typealias Runner = (_ executable: String, _ arguments: [String], _ timeout: TimeInterval)
        throws -> CswapCLI.Output

    static let defaultExecutablePath = "/Applications/Orca.app/Contents/Resources/bin/orca"

    static var defaultBackupDirectory: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".claude-swap-backup/antigravity", isDirectory: true)
    }

    let executablePath: String
    let backupDirectory: URL
    private let runner: Runner

    init(
        executablePath: String = OrcaAccounts.defaultExecutablePath,
        backupDirectory: URL = OrcaAccounts.defaultBackupDirectory,
        runner: @escaping Runner = { executable, arguments, timeout in
            try CswapCLI.run(executable: executable, arguments: arguments, timeout: timeout)
        }
    ) {
        self.executablePath = executablePath
        self.backupDirectory = backupDirectory
        self.runner = runner
    }

    var isInstalled: Bool {
        FileManager.default.isExecutableFile(atPath: executablePath)
    }

    /// `orca account list --json`, decoding only the Antigravity section.
    func list() throws -> Snapshot {
        let output: CswapCLI.Output
        do {
            output = try runner(executablePath, ["account", "list", "--json"], Timeout.list)
        } catch {
            throw Failure.commandFailed
        }
        guard output.status == 0 else { throw Failure.commandFailed }
        do {
            return try JSONDecoder().decode(Envelope.self, from: output.stdout).snapshot()
        } catch {
            throw Failure.invalidResponse
        }
    }

    /// Selects `email` for Orca's new agents only when the just-read list has
    /// exactly one matching email, then requires a fresh list to confirm the
    /// selected ID actually changed.
    @discardableResult
    func select(expectedID: String, email: String) throws -> Snapshot {
        let descriptor = try acquireLock()
        defer { close(descriptor) }

        if FileManager.default.fileExists(atPath: restoreMarkerURL.path) {
            throw Failure.restorePending
        }

        let before = try list()
        let matches = before.accounts.filter { $0.matches(email: email) }
        guard !matches.isEmpty else { throw Failure.accountNotFound }
        guard matches.count == 1, let target = matches.first else {
            throw Failure.ambiguousAccount
        }

        guard target.id == expectedID, !target.id.isEmpty else { throw Failure.accountNotFound }
        if before.selectedAccountId == target.id { return before }

        let command = [
            "account", "select", "--agent", "antigravity",
            "--account", target.id, "--json",
        ]
        let output: CswapCLI.Output
        do {
            output = try runner(executablePath, command, Timeout.select)
        } catch {
            throw Failure.commandFailed
        }
        guard output.status == 0 else { throw Failure.commandFailed }

        let after = try list()
        guard after.selectedAccountId == target.id,
              after.accounts.filter({ $0.matches(email: email) }).map(\.id) == [target.id] else {
            throw Failure.confirmationMismatch
        }
        return after
    }

    // MARK: - Locking

    private var restoreMarkerURL: URL {
        backupDirectory.appendingPathComponent("restore-pending.json")
    }

    private func acquireLock() throws -> Int32 {
        let fileManager = FileManager.default
        do {
            try fileManager.createDirectory(
                at: backupDirectory, withIntermediateDirectories: true
            )
        } catch {
            throw Failure.lockUnavailable
        }

        let lockURL = backupDirectory.appendingPathComponent(".lock")
        let descriptor = open(lockURL.path, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0o600)
        guard descriptor >= 0 else { throw Failure.lockUnavailable }
        guard flock(descriptor, LOCK_EX | LOCK_NB) == 0 else {
            close(descriptor)
            throw Failure.lockUnavailable
        }
        return descriptor
    }

    // MARK: - Decoding

    private struct Envelope: Decodable {
        let ok: Bool
        let result: ResultBody?

        func snapshot() throws -> Snapshot {
            guard ok, let antigravity = result?.antigravity else {
                throw Failure.invalidResponse
            }
            let ids = antigravity.accounts.map(\.id)
            guard Set(ids).count == ids.count, !ids.contains("") else {
                throw Failure.invalidResponse
            }
            return antigravity
        }
    }

    private struct ResultBody: Decodable {
        let antigravity: Snapshot?
    }

    private enum Timeout {
        static let list: TimeInterval = 15
        static let select: TimeInterval = 30
    }
}
