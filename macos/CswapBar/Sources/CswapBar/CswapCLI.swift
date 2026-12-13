import AppKit
import Darwin
import Foundation

/// Runs the `cswap` command line tool and decodes its `--json` output.
///
/// The app never touches credentials itself: everything goes through cswap,
/// which already handles the Keychain, locking, token refresh and the usage
/// API's rate limits.
enum CswapCLI {
    static let pathDefaultsKey = "cswapPath"

    /// Existing per-service limits. A combined snapshot adds them up instead
    /// of reusing one service's timeout for the whole batch.
    enum Timeout {
        static let claude: TimeInterval = 90
        static let chatgpt: TimeInterval = 30
        static let antigravity: TimeInterval = 120
        /// Orca selection plus the shared agy login, verified under one lock.
        static let antigravitySync: TimeInterval = 180
        /// Room to put the live Antigravity login back after a swap.
        static let antigravityRecovery: TimeInterval = 15
        /// Process start and JSON serialization around the provider work.
        static let processStartup: TimeInterval = 5
    }

    enum Failure: LocalizedError {
        case notFound
        case timedOut
        case command(String)
        case decode(String)

        var errorDescription: String? {
            switch self {
            case .notFound:
                return "claude-swap was not found: this app was built without its bundled copy. Rebuild it with build-app.sh, or set the path of an installed cswap in Settings."
            case .timedOut:
                return "cswap did not answer in time."
            case .command(let message):
                return message
            case .decode(let message):
                return "Unexpected output from cswap: \(message)"
            }
        }
    }

    struct Output {
        let status: Int32
        let stdout: Data
        let stderr: String
    }

    /// Directories a GUI app's minimal PATH lacks but where cswap usually is.
    static var extraPathDirectories: [String] {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return ["\(home)/.local/bin", "/opt/homebrew/bin", "/usr/local/bin"]
    }

    // MARK: - Locating cswap

    /// How to invoke cswap: an executable plus leading arguments.
    struct Invocation {
        let executable: String
        let leadingArguments: [String]
        let isBundled: Bool

        var summary: String {
            isBundled ? "bundled claude-swap" : executable
        }
    }

    /// The Python runtime with claude-swap that build-app.sh puts in the app.
    static var bundledPython: String? {
        guard let resources = Bundle.main.resourceURL else { return nil }
        let python = resources.appendingPathComponent("runtime/bin/python3").path
        return FileManager.default.isExecutableFile(atPath: python) ? python : nil
    }

    /// A path set in Settings wins; then the bundled copy; then an installed cswap.
    static func locate() -> Invocation? {
        let fm = FileManager.default
        if let custom = UserDefaults.standard.string(forKey: pathDefaultsKey),
           !custom.isEmpty {
            let expanded = (custom as NSString).expandingTildeInPath
            guard fm.isExecutableFile(atPath: expanded) else { return nil }
            return Invocation(executable: expanded, leadingArguments: [], isBundled: false)
        }
        if let python = bundledPython {
            return Invocation(executable: python, leadingArguments: ["-m", "claude_swap"], isBundled: true)
        }
        for dir in extraPathDirectories {
            let candidate = dir + "/cswap"
            if fm.isExecutableFile(atPath: candidate) {
                return Invocation(executable: candidate, leadingArguments: [], isBundled: false)
            }
        }
        // Last resort: ask the user's login shell, which sees their PATH.
        if let out = try? run(executable: "/bin/zsh",
                              arguments: ["-lc", "command -v cswap"],
                              timeout: 5) {
            let path = String(decoding: out.stdout, as: UTF8.self)
                .trimmingCharacters(in: .whitespacesAndNewlines)
            if !path.isEmpty, fm.isExecutableFile(atPath: path) {
                return Invocation(executable: path, leadingArguments: [], isBundled: false)
            }
        }
        return nil
    }

    // MARK: - Integrated snapshot

    /// Runs at most one `cswap snapshot` for the whole batch. Each provider's
    /// result is decoded on its own, so one failure cannot discard the others.
    /// A return value always covers every requested provider.
    static func snapshot(_ providers: [Provider]) -> [Provider: Result<ProviderPayload, Error>] {
        let ordered = orderedProviders(providers)
        guard !ordered.isEmpty else { return [:] }
        guard let invocation = locate() else {
            return failures(ordered, error: Failure.notFound)
        }
        return snapshot(
            ordered,
            invocation: invocation,
            cache: .shared,
            runner: { invocation, arguments, timeout in
                try run(
                    executable: invocation.executable,
                    arguments: invocation.leadingArguments + arguments,
                    timeout: timeout,
                    bundledPython: invocation.isBundled
                )
            }
        )
    }

    /// Test seam: the invocation, support cache and process runner are all
    /// explicit, so tests never locate or run a real cswap.
    static func snapshot(
        _ providers: [Provider],
        invocation: Invocation,
        cache: SnapshotCapabilityCache,
        runner: (Invocation, [String], TimeInterval) throws -> Output
    ) -> [Provider: Result<ProviderPayload, Error>] {
        let ordered = orderedProviders(providers)
        guard !ordered.isEmpty else { return [:] }

        let key = cache.key(for: invocation)
        if !invocation.isBundled, cache.isUnsupported(key) {
            return loadIndividually(ordered, invocation: invocation, cache: cache, runner: runner)
        }

        let arguments = [
            "snapshot", "--json", "--providers",
            ordered.map(\.rawValue).joined(separator: ","),
        ]
        do {
            let output = try runner(invocation, arguments, snapshotTimeout(for: ordered))
            if !invocation.isBundled, isExplicitlyUnsupported(output, command: "snapshot") {
                cache.markUnsupported(key)
                return loadIndividually(ordered, invocation: invocation, cache: cache, runner: runner)
            }
            guard output.status == 0 else {
                return failures(ordered, error: commandFailure(output))
            }
            return SnapshotDecoder.decode(output.stdout, requested: ordered)
        } catch {
            // Ordinary errors and timeouts do not re-run the whole batch.
            return failures(ordered, error: error)
        }
    }

    /// Per-service limits plus Antigravity's recovery margin and a startup
    /// allowance, never one 90-second limit for the combined call.
    static func snapshotTimeout(for providers: [Provider]) -> TimeInterval {
        var total: TimeInterval = Timeout.processStartup
        for provider in providers {
            switch provider {
            case .claude: total += Timeout.claude
            case .chatgpt: total += Timeout.chatgpt
            case .antigravity: total += Timeout.antigravity
            }
        }
        if providers.contains(.antigravity) {
            total += Timeout.antigravityRecovery
        }
        return total
    }

    /// Remembers that one external executable rejected `snapshot`, so normal
    /// deadlines do not pay for the same failed probe every time. The key
    /// includes the file's size and modification date: replacing the binary
    /// in place rechecks even when its path is unchanged.
    final class SnapshotCapabilityCache {
        static let shared = SnapshotCapabilityCache()

        private let lock = NSLock()
        private var unsupported: Set<String> = []
        private var versions: [String: String] = [:]

        func recordVersion(_ version: String, for invocation: Invocation) {
            lock.lock()
            versions[invocation.executable] = version
            lock.unlock()
        }

        func key(for invocation: Invocation) -> String {
            var key = invocation.executable + "\u{0}"
                + invocation.leadingArguments.joined(separator: "\u{0}")
            if let attributes = try? FileManager.default.attributesOfItem(
                atPath: invocation.executable
            ) {
                key += "\u{0}\(attributes[.size] ?? 0)"
                key += "\u{0}\(String(describing: attributes[.modificationDate] ?? ""))"
            }
            lock.lock()
            defer { lock.unlock() }
            return key + "\u{0}" + (versions[invocation.executable] ?? "")
        }

        func isUnsupported(_ key: String) -> Bool {
            lock.lock()
            defer { lock.unlock() }
            return unsupported.contains(key)
        }

        func markUnsupported(_ key: String) {
            lock.lock()
            unsupported.insert(key)
            lock.unlock()
        }
    }

    private static func orderedProviders(_ providers: [Provider]) -> [Provider] {
        Provider.allCases.filter { providers.contains($0) }
    }

    private static func failures(
        _ providers: [Provider],
        error: Error
    ) -> [Provider: Result<ProviderPayload, Error>] {
        Dictionary(uniqueKeysWithValues: providers.map { ($0, .failure(error)) })
    }

    /// Only an explicit "this CLI does not know the command" answer may switch
    /// to the legacy individual commands. Raw stderr stays inside the app.
    private static func isExplicitlyUnsupported(_ output: Output, command: String) -> Bool {
        guard output.status != 0 else { return false }
        let text = output.stderr.lowercased()
        return ["unrecognized arguments:", "unknown command", "invalid choice:"].contains { prefix in
            guard let range = text.range(of: prefix) else { return false }
            let first = text[range.upperBound...].split(whereSeparator: { $0.isWhitespace }).first
            return first?.trimmingCharacters(in: CharacterSet(charactersIn: "'\".:")) == command
        }
    }

    private static func loadIndividually(
        _ providers: [Provider],
        invocation: Invocation,
        cache: SnapshotCapabilityCache,
        runner: (Invocation, [String], TimeInterval) throws -> Output
    ) -> [Provider: Result<ProviderPayload, Error>] {
        var results: [Provider: Result<ProviderPayload, Error>] = [:]
        for provider in providers {
            results[provider] = Result {
                try load(provider, invocation: invocation, cache: cache, runner: runner)
            }
        }
        return results
    }

    private static func load(
        _ provider: Provider,
        invocation: Invocation,
        cache: SnapshotCapabilityCache,
        runner: (Invocation, [String], TimeInterval) throws -> Output
    ) throws -> ProviderPayload {
        switch provider {
        case .claude:
            return .claude(try decode(
                AccountList.self,
                from: runner(invocation, ["list", "--json"], Timeout.claude)
            ))
        case .chatgpt:
            return .chatgpt(try decode(
                ChatGPTUsage.self,
                from: runner(invocation, ["chatgpt", "--json"], Timeout.chatgpt)
            ))
        case .antigravity:
            let key = cache.key(for: invocation) + "/antigravity"
            if cache.isUnsupported(key) {
                return try loadLegacyGemini(invocation: invocation, runner: runner)
            }
            let output = try runner(
                invocation, ["antigravity", "list", "--json"], Timeout.antigravity
            )
            if isExplicitlyUnsupported(output, command: "list")
                || isExplicitlyUnsupported(output, command: "antigravity") {
                cache.markUnsupported(key)
                return try loadLegacyGemini(invocation: invocation, runner: runner)
            }
            return .antigravity(try decode(AntigravityAccountList.self, from: output))
        }
    }

    /// Older cswap builds only know the single-account `gemini --json` form.
    private static func loadLegacyGemini(
        invocation: Invocation,
        runner: (Invocation, [String], TimeInterval) throws -> Output
    ) throws -> ProviderPayload {
        let output = try runner(invocation, ["gemini", "--json"], Timeout.antigravity)
        if isExplicitlyUnsupported(output, command: "gemini") {
            throw Failure.command(
                "This cswap version does not support multiple Antigravity accounts — update claude-swap to manage them."
            )
        }
        let usage = try decode(GeminiUsage.self, from: output)
        return .antigravity(AntigravityAccountList(accounts: [
            AntigravityAccount(
                email: usage.email,
                active: true,
                saved: false,
                usage: usage,
                error: "This cswap version only shows the signed-in Antigravity account — update claude-swap to manage several."
            )
        ]))
    }

    static func removeAntigravityAccount(_ email: String) throws {
        _ = try checked(runCswap(["antigravity", "remove", email, "--json"], timeout: 60))
    }

    /// `cswap antigravity sync`: Orca's selected account and the shared agy
    /// login move together. The Python side holds the Antigravity lock, checks
    /// the restore marker and Keychain, verifies `agy login --status`, and
    /// confirms the Orca selection before returning success.
    static func syncAntigravityAccount(accountID: String, email: String) throws {
        _ = try checked(runCswap(
            ["antigravity", "sync", "--account", accountID, "--email", email, "--json"],
            timeout: Timeout.antigravitySync
        ))
    }

    static func switchTo(_ number: Int) throws {
        _ = try checked(runCswap(["switch", String(number), "--json"], timeout: 90))
    }

    static func switchBest() throws {
        _ = try checked(runCswap(["switch", "--strategy", "best", "--json"], timeout: 90))
    }

    /// `cswap remove N --yes`.
    static func removeAccount(_ number: Int) throws {
        _ = try checked(runCswap(["remove", String(number), "--yes"], timeout: 60))
    }

    /// `cswap add`: back up the current Claude Code login as an account.
    static func addCurrentLogin() throws {
        _ = try checked(runCswap(["add"], timeout: 90))
    }

    /// Open Terminal to sign in with `claude auth login`, then import the
    /// login with `cswap add` (an account it already has is updated).
    ///
    /// Writes a throwaway `.command` script and opens it, which needs no
    /// Automation permission; the script deletes itself when it starts.
    static func openLoginInTerminal(email: String?, backupCurrent: Bool) throws {
        guard let cswap = locate() else { throw Failure.notFound }
        let command: [String]
        if cswap.isBundled, let launcher = bundledLauncher {
            command = [launcher]
        } else {
            command = [cswap.executable] + cswap.leadingArguments
        }
        let cswapLine = command.map(shellQuote).joined(separator: " ")
        var login = "claude auth login --claudeai"
        if let email { login += " --email " + shellQuote(email) }
        let backup = backupCurrent
            ? "echo 'Saving the current login in Claude Swap first...'\n  cswap add >/dev/null 2>&1 || true"
            : ":"
        let script = """
        #!/bin/sh
        rm -f "$0"
        clear
        cswap() { \(cswapLine) "$@"; }
        if ! command -v claude >/dev/null 2>&1; then
          echo "Claude Code (the claude command) was not found in this Terminal."
          echo "Install Claude Code, then try again."
        else
          \(backup)
          echo "Opening the Claude sign-in page in your browser..."
          echo
          if \(login); then
            echo
            cswap add
          else
            echo
            echo "Sign-in did not finish, so nothing was added."
          fi
        fi
        echo
        printf 'You can close this window.'
        read -r _
        """
        try openTerminalScript(script)
    }

    /// Open Terminal to add an Antigravity account. `cswap antigravity login`
    /// saves the current login, runs the browser sign-in, saves the new
    /// account and restores the original one.
    static func openAntigravityLoginInTerminal() throws {
        guard let cswap = locate() else { throw Failure.notFound }
        let cache = SnapshotCapabilityCache.shared
        if cache.isUnsupported(cache.key(for: cswap) + "/antigravity") {
            throw Failure.command("Update claude-swap to manage multiple Antigravity accounts.")
        }
        let command: [String]
        if cswap.isBundled, let launcher = bundledLauncher {
            command = [launcher]
        } else {
            command = [cswap.executable] + cswap.leadingArguments
        }
        let cswapLine = command.map(shellQuote).joined(separator: " ")
        let script = """
        #!/bin/sh
        rm -f "$0"
        clear
        cswap() { \(cswapLine) "$@"; }
        if ! command -v agy >/dev/null 2>&1; then
          echo "Antigravity CLI (agy) was not found in this Terminal."
          echo "Install Antigravity (https://antigravity.google), then try again."
        else
          echo "Opening the Antigravity sign-in page in your browser..."
          echo
          if cswap antigravity login; then
            :
          else
            echo "Sign-in did not finish, so nothing was added."
          fi
        fi
        echo
        printf 'You can close this window.'
        read -r _
        """
        try openTerminalScript(script)
    }

    /// Writes a throwaway `.command` script and opens it in Terminal.
    private static func openTerminalScript(_ script: String) throws {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("claude-swap-\(UUID().uuidString).command")
        try script.write(to: url, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: url.path)
        guard NSWorkspace.shared.open(url) else {
            throw Failure.command("Could not open Terminal.")
        }
    }

    /// The `cswap` launcher build-app.sh puts in the bundle.
    static var bundledLauncher: String? {
        guard let resources = Bundle.main.resourceURL else { return nil }
        let path = resources.appendingPathComponent("bin/cswap").path
        return FileManager.default.isExecutableFile(atPath: path) ? path : nil
    }

    static func shellQuote(_ value: String) -> String {
        "'" + value.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }

    // MARK: - Plumbing

    private static func runCswap(
        _ arguments: [String],
        timeout: TimeInterval,
        input: Data? = nil
    ) throws -> Output {
        guard let cswap = locate() else { throw Failure.notFound }
        return try run(
            executable: cswap.executable,
            arguments: cswap.leadingArguments + arguments,
            timeout: timeout,
            bundledPython: cswap.isBundled,
            input: input
        )
    }

    /// `cswap --version` of whichever copy is in use, for the Settings panel.
    static func version() -> String? {
        guard let invocation = locate(),
              let out = try? run(executable: invocation.executable,
                                 arguments: invocation.leadingArguments + ["--version"],
                                 timeout: 15, bundledPython: invocation.isBundled),
              out.status == 0 else {
            return nil
        }
        let text = String(decoding: out.stdout, as: UTF8.self)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard let version = text.split(separator: " ").last.map(String.init) else { return nil }
        SnapshotCapabilityCache.shared.recordVersion(version, for: invocation)
        return version
    }

    /// Throws the CLI's own error message on a non-zero exit.
    private static func checked(_ output: Output) throws -> Output {
        guard output.status == 0 else { throw commandFailure(output) }
        return output
    }

    private static func decode<T: Decodable>(_ type: T.Type, from output: Output) throws -> T {
        _ = try checked(output)
        do {
            return try JSONDecoder().decode(T.self, from: output.stdout)
        } catch {
            throw Failure.decode(SecretText.redacted(error.localizedDescription))
        }
    }

    private static func commandFailure(_ output: Output) -> Failure {
        // --json errors arrive on stdout as {"schemaVersion":1,"error":{...}}.
        if let envelope = try? JSONDecoder().decode(CLIErrorEnvelope.self, from: output.stdout) {
            return .command(SecretText.redacted(envelope.error.message))
        }
        if isExplicitlyUnsupported(output, command: "antigravity") {
            return .command("This cswap version does not support this command — update claude-swap.")
        }
        // Raw stderr can carry paths, account emails and credentials, so it is
        // never copied into the panel. The exit status is the safe signal.
        return .command("cswap exited with status \(output.status).")
    }

    static func run(
        executable: String,
        arguments: [String],
        timeout: TimeInterval,
        bundledPython: Bool = false,
        input: Data? = nil
    ) throws -> Output {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments

        var env = ProcessInfo.processInfo.environment
        let basePath = env["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        env["PATH"] = (extraPathDirectories + [basePath]).joined(separator: ":")
        env["NO_COLOR"] = "1"
        if bundledPython {
            // Keep the bundled runtime isolated from any Python setup of the
            // user's, and never write bytecode into the signed app bundle.
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONNOUSERSITE"] = "1"
            env.removeValue(forKey: "PYTHONPATH")
            env.removeValue(forKey: "PYTHONHOME")
        }
        process.environment = env

        let outPipe = Pipe()
        let errPipe = Pipe()
        process.standardOutput = outPipe
        process.standardError = errPipe
        let inPipe: Pipe? = input == nil ? nil : Pipe()
        if let inPipe {
            process.standardInput = inPipe
        } else {
            process.standardInput = FileHandle.nullDevice
        }

        let group = DispatchGroup()
        group.enter()
        process.terminationHandler = { _ in group.leave() }
        do {
            try process.run()
        } catch {
            throw Failure.command("Could not start \(executable): \(error.localizedDescription)")
        }
        if let inPipe, let input {
            inPipe.fileHandleForWriting.write(input)
            try? inPipe.fileHandleForWriting.close()
        }

        // Drain both pipes concurrently so a large output can't block the child.
        let box = OutputBox()
        group.enter()
        DispatchQueue.global(qos: .utility).async {
            box.setStdout(outPipe.fileHandleForReading.readDataToEndOfFile())
            group.leave()
        }
        group.enter()
        DispatchQueue.global(qos: .utility).async {
            box.setStderr(errPipe.fileHandleForReading.readDataToEndOfFile())
            group.leave()
        }

        if group.wait(timeout: .now() + timeout) == .timedOut {
            if process.isRunning { process.terminate() }
            if group.wait(timeout: .now() + 2) == .timedOut {
                // A child that ignores SIGTERM still has to release its pipes
                // and go away before the next deadline can start.
                if process.isRunning { kill(process.processIdentifier, SIGKILL) }
                _ = group.wait(timeout: .now() + 1)
            }
            try? inPipe?.fileHandleForWriting.close()
            process.waitUntilExit()
            throw Failure.timedOut
        }
        process.waitUntilExit()
        return Output(
            status: process.terminationStatus,
            stdout: box.stdout,
            stderr: String(decoding: box.stderr, as: UTF8.self)
        )
    }
}

/// Thread-safe holder for the two pipe readers' results.
private final class OutputBox: @unchecked Sendable {
    private let lock = NSLock()
    private var out = Data()
    private var err = Data()

    func setStdout(_ data: Data) { lock.lock(); out = data; lock.unlock() }
    func setStderr(_ data: Data) { lock.lock(); err = data; lock.unlock() }
    var stdout: Data { lock.lock(); defer { lock.unlock() }; return out }
    var stderr: Data { lock.lock(); defer { lock.unlock() }; return err }
}
