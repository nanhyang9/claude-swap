// 가짜 Orca runner와 임시 폴더로 계정 전환의 대상 확인, 잠금, 오류 마스킹을 검증하는 시험

import Darwin
import XCTest
@testable import CswapBar

final class OrcaAccountsTests: XCTestCase {

    private var tempDirectory: URL!

    override func setUpWithError() throws {
        tempDirectory = FileManager.default.temporaryDirectory
            .appendingPathComponent("orca-accounts-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(
            at: tempDirectory, withIntermediateDirectories: true
        )
    }

    override func tearDownWithError() throws {
        if let tempDirectory {
            try? FileManager.default.removeItem(at: tempDirectory)
        }
    }

    // MARK: - Fixtures

    private final class FakeRunner {
        var calls: [[String]] = []
        var outputs: [CswapCLI.Output] = []

        func run(
            executable: String, arguments: [String], timeout: TimeInterval
        ) throws -> CswapCLI.Output {
            calls.append(arguments)
            guard !outputs.isEmpty else { throw MissingOutput() }
            return outputs.removeFirst()
        }

        private struct MissingOutput: Error {}
    }

    private func orca(_ runner: FakeRunner) -> OrcaAccounts {
        OrcaAccounts(
            executablePath: "/nonexistent/Orca.app/Contents/Resources/bin/orca",
            backupDirectory: tempDirectory,
            runner: runner.run
        )
    }

    private func output(
        _ json: String, status: Int32 = 0, stderr: String = ""
    ) -> CswapCLI.Output {
        CswapCLI.Output(status: status, stdout: Data(json.utf8), stderr: stderr)
    }

    private func listJSON(
        selected: String?, accounts: [(id: String, email: String?)]
    ) -> String {
        let rows = accounts.map { account -> String in
            let email = account.email.map { "\"\($0)\"" } ?? "null"
            return """
            {"id":"\(account.id)","email":\(email),"name":"ignored"}
            """
        }.joined(separator: ",")
        let selectedJSON = selected.map { "\"\($0)\"" } ?? "null"
        return """
        {"ok":true,"result":{"antigravity":{"selectedAccountId":\(selectedJSON),\
        "accounts":[\(rows)],"extra":"ignored"},"chatgpt":{"selectedAccountId":"other"}}}
        """
    }

    private func assertFailure(
        _ expected: OrcaAccounts.Failure,
        file: StaticString = #filePath,
        line: UInt = #line,
        _ body: () throws -> Void
    ) {
        XCTAssertThrowsError(try body(), file: file, line: line) { error in
            XCTAssertEqual(
                (error as? OrcaAccounts.Failure)?.errorDescription,
                expected.errorDescription,
                file: file, line: line
            )
        }
    }

    // MARK: - Selection

    func testSelectUsesFreshListIDAndConfirmsNewSelection() throws {
        let runner = FakeRunner()
        runner.outputs = [
            output(listJSON(
                selected: "id-old",
                accounts: [
                    (id: "id-old", email: "other@example.com"),
                    (id: "id-new", email: "Target@Example.com"),
                ]
            )),
            output(#"{"ok":true,"result":{}}"#),
            output(listJSON(
                selected: "id-new",
                accounts: [
                    (id: "id-old", email: "other@example.com"),
                    (id: "id-new", email: "target@example.com"),
                ]
            )),
        ]

        let snapshot = try orca(runner)
            .select(expectedID: "id-new", email: "target@EXAMPLE.com")

        XCTAssertEqual(snapshot.selectedAccountId, "id-new")
        XCTAssertEqual(runner.calls, [
            ["account", "list", "--json"],
            ["account", "select", "--agent", "antigravity", "--account", "id-new", "--json"],
            ["account", "list", "--json"],
        ])

        // The switch lock is released for the next change.
        let lockURL = tempDirectory.appendingPathComponent(".lock")
        let descriptor = open(lockURL.path, O_RDWR)
        XCTAssertGreaterThanOrEqual(descriptor, 0)
        if descriptor >= 0 {
            defer {
                _ = flock(descriptor, LOCK_UN)
                _ = close(descriptor)
            }
            XCTAssertEqual(flock(descriptor, LOCK_EX | LOCK_NB), 0)
        }
    }

    func testSelectRejectsUnconfirmedSelection() throws {
        let runner = FakeRunner()
        runner.outputs = [
            output(listJSON(
                selected: "id-old",
                accounts: [(id: "id-new", email: "target@example.com")]
            )),
            output(#"{"ok":true,"result":{}}"#),
            output(listJSON(
                selected: "id-old",
                accounts: [(id: "id-new", email: "target@example.com")]
            )),
        ]

        assertFailure(.confirmationMismatch) {
            _ = try orca(runner)
                .select(expectedID: "id-new", email: "target@example.com")
        }
        XCTAssertEqual(runner.calls.count, 3)
    }

    func testSelectRejectsDuplicateEmailBeforeRunningSelect() throws {
        let runner = FakeRunner()
        runner.outputs = [
            output(listJSON(
                selected: "id-1",
                accounts: [
                    (id: "id-1", email: "same@example.com"),
                    (id: "id-2", email: "SAME@example.com"),
                ]
            )),
        ]

        assertFailure(.ambiguousAccount) {
            _ = try orca(runner)
                .select(expectedID: "id-new", email: "same@example.com")
        }
        XCTAssertEqual(runner.calls.count, 1, "no select command may run")
    }

    func testSelectRejectsUnknownEmailBeforeRunningSelect() throws {
        let runner = FakeRunner()
        runner.outputs = [
            output(listJSON(
                selected: "id-1",
                accounts: [(id: "id-1", email: "other@example.com")]
            )),
        ]

        assertFailure(.accountNotFound) {
            _ = try orca(runner)
                .select(expectedID: "id-new", email: "target@example.com")
        }
        XCTAssertEqual(runner.calls.count, 1, "no select command may run")
    }

    func testReplacedAccountCannotTakeOverExistingButton() {
        let runner = FakeRunner()
        runner.outputs = [output(listJSON(selected: nil, accounts: [("replacement", "a@example.com")]))]
        assertFailure(.accountNotFound) {
            try orca(runner).select(expectedID: "original", email: "a@example.com")
        }
        XCTAssertEqual(runner.calls.count, 1)
    }

    func testConfirmationRequiresMatchingIdentity() {
        let runner = FakeRunner()
        runner.outputs = [
            output(listJSON(selected: nil, accounts: [("id-new", "a@example.com")])),
            output(#"{"ok":true}"#),
            output(listJSON(selected: "id-new", accounts: [("id-new", "b@example.com")]))
        ]
        assertFailure(.confirmationMismatch) {
            try orca(runner).select(expectedID: "id-new", email: "a@example.com")
        }
    }

    func testAlreadySelectedDoesNotRunSelectAgain() throws {
        let runner = FakeRunner()
        runner.outputs = [output(listJSON(selected: "id-new", accounts: [("id-new", "a@example.com")]))]
        let result = try orca(runner).select(expectedID: "id-new", email: "a@example.com")
        XCTAssertEqual(result.selectedAccountId, "id-new")
        XCTAssertEqual(runner.calls.count, 1)
    }

    // MARK: - Lock and restore marker

    func testSelectFailsWhileAnotherLockHolderRuns() throws {
        let runner = FakeRunner()
        let lockURL = tempDirectory.appendingPathComponent(".lock")
        let descriptor = open(lockURL.path, O_CREAT | O_RDWR, 0o600)
        XCTAssertGreaterThanOrEqual(descriptor, 0)
        guard descriptor >= 0 else { return }
        defer {
            _ = flock(descriptor, LOCK_UN)
            _ = close(descriptor)
        }
        XCTAssertEqual(flock(descriptor, LOCK_EX | LOCK_NB), 0)

        assertFailure(.lockUnavailable) {
            _ = try orca(runner)
                .select(expectedID: "id-new", email: "target@example.com")
        }
        XCTAssertTrue(runner.calls.isEmpty)
    }

    func testSelectRejectsPendingRestoreMarker() throws {
        let runner = FakeRunner()
        try Data("{}".utf8).write(
            to: tempDirectory.appendingPathComponent("restore-pending.json")
        )

        assertFailure(.restorePending) {
            _ = try orca(runner)
                .select(expectedID: "id-new", email: "target@example.com")
        }
        XCTAssertTrue(runner.calls.isEmpty)
    }

    // MARK: - Error masking

    func testFailedSelectDoesNotLeakEmailIDOrOutput() throws {
        let runner = FakeRunner()
        let secret = "target@example.com id-new token=SEKRET"
        runner.outputs = [
            output(listJSON(
                selected: "id-old",
                accounts: [(id: "id-new", email: "target@example.com")]
            )),
            CswapCLI.Output(status: 1, stdout: Data(secret.utf8), stderr: secret),
        ]

        XCTAssertThrowsError(
            try orca(runner).select(expectedID: "id-new", email: "target@example.com")
        ) { error in
            let message = error.localizedDescription
            XCTAssertEqual(message, OrcaAccounts.Failure.commandFailed.errorDescription)
            XCTAssertFalse(message.contains("target@example.com"))
            XCTAssertFalse(message.contains("id-new"))
            XCTAssertFalse(message.contains("SEKRET"))
        }
        XCTAssertEqual(runner.calls.count, 2, "no confirmation list after a failure")
    }
}
