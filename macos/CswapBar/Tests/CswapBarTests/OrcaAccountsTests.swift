// 가짜 Orca runner와 sync 클로저로 선택 검증, 동기화 요청, 상태 표시 모델을 검증하는 시험

import XCTest
@testable import CswapBar

final class OrcaAccountsTests: XCTestCase {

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

    private final class FakeSync {
        private(set) var calls: [(id: String, email: String)] = []
        var error: Error?

        func sync(_ accountID: String, _ email: String) throws {
            calls.append((id: accountID, email: email))
            if let error { throw error }
        }
    }

    private func orca(_ runner: FakeRunner, sync: FakeSync = FakeSync()) -> OrcaAccounts {
        OrcaAccounts(
            executablePath: "/nonexistent/Orca.app/Contents/Resources/bin/orca",
            runner: runner.run,
            sync: sync.sync
        )
    }

    private func output(
        _ json: String, status: Int32 = 0, stderr: String = ""
    ) -> CswapCLI.Output {
        CswapCLI.Output(status: status, stdout: Data(json.utf8), stderr: stderr)
    }

    private func listJSON(
        selected: String?,
        active: String? = nil,
        chatUsesAgy: Bool? = nil,
        chatAgySignedOut: Bool? = nil,
        accounts: [(id: String, email: String?)]
    ) -> String {
        let rows = accounts.map { account -> String in
            let email = account.email.map { "\"\($0)\"" } ?? "null"
            return """
            {"id":"\(account.id)","email":\(email),"name":"ignored"}
            """
        }.joined(separator: ",")
        var fields = [
            "\"selectedAccountId\":\(selected.map { "\"\($0)\"" } ?? "null")",
            "\"accounts\":[\(rows)]",
        ]
        if let active { fields.append("\"activeAccountId\":\"\(active)\"") }
        if let chatUsesAgy { fields.append("\"chatUsesAgy\":\(chatUsesAgy)") }
        if let chatAgySignedOut {
            fields.append("\"chatAgySignedOut\":\(chatAgySignedOut)")
        }
        return """
        {"ok":true,"result":{"antigravity":{\(fields.joined(separator: ","))},\
        "chatgpt":{"selectedAccountId":"other"}}}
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

    func testSelectRunsSyncBeforeConfirmingFreshList() throws {
        let runner = FakeRunner()
        let sync = FakeSync()
        runner.outputs = [
            output(listJSON(
                selected: "id-old",
                accounts: [
                    (id: "id-old", email: "other@example.com"),
                    (id: "id-new", email: "Target@Example.com"),
                ]
            )),
            output(listJSON(
                selected: "id-new",
                accounts: [
                    (id: "id-old", email: "other@example.com"),
                    (id: "id-new", email: "target@example.com"),
                ]
            )),
        ]

        let snapshot = try orca(runner, sync: sync)
            .select(expectedID: "id-new", email: "target@EXAMPLE.com")

        XCTAssertEqual(snapshot.selectedAccountId, "id-new")
        XCTAssertEqual(sync.calls.map(\.id), ["id-new"])
        XCTAssertEqual(sync.calls.map(\.email), ["target@EXAMPLE.com"])
        XCTAssertEqual(runner.calls, [
            ["account", "list", "--json"],
            ["account", "list", "--json"],
        ], "Swift must ask cswap to sync instead of running orca account select")
    }

    func testSelectRejectsUnconfirmedSelection() throws {
        let runner = FakeRunner()
        let sync = FakeSync()
        runner.outputs = [
            output(listJSON(
                selected: "id-old",
                accounts: [(id: "id-new", email: "target@example.com")]
            )),
            output(listJSON(
                selected: "id-old",
                accounts: [(id: "id-new", email: "target@example.com")]
            )),
        ]

        assertFailure(.confirmationMismatch) {
            _ = try orca(runner, sync: sync)
                .select(expectedID: "id-new", email: "target@example.com")
        }
        XCTAssertEqual(sync.calls.count, 1)
        XCTAssertEqual(runner.calls.count, 2)
    }

    func testSelectRejectsDuplicateEmailBeforeRunningSync() throws {
        let runner = FakeRunner()
        let sync = FakeSync()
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
            _ = try orca(runner, sync: sync)
                .select(expectedID: "id-new", email: "same@example.com")
        }
        XCTAssertTrue(sync.calls.isEmpty)
        XCTAssertEqual(runner.calls.count, 1, "no sync may run")
    }

    func testSelectRejectsUnknownEmailBeforeRunningSync() throws {
        let runner = FakeRunner()
        let sync = FakeSync()
        runner.outputs = [
            output(listJSON(
                selected: "id-1",
                accounts: [(id: "id-1", email: "other@example.com")]
            )),
        ]

        assertFailure(.accountNotFound) {
            _ = try orca(runner, sync: sync)
                .select(expectedID: "id-new", email: "target@example.com")
        }
        XCTAssertTrue(sync.calls.isEmpty)
        XCTAssertEqual(runner.calls.count, 1, "no sync may run")
    }

    func testDuplicateIDsAreRejectedBeforeRunningSync() throws {
        let runner = FakeRunner()
        let sync = FakeSync()
        runner.outputs = [
            output(listJSON(
                selected: "same",
                accounts: [
                    (id: "same", email: "a@example.com"),
                    (id: "same", email: "b@example.com"),
                ]
            )),
        ]

        assertFailure(.invalidResponse) {
            _ = try orca(runner, sync: sync)
                .select(expectedID: "same", email: "a@example.com")
        }
        XCTAssertTrue(sync.calls.isEmpty)
    }

    func testReplacedAccountCannotTakeOverExistingButton() {
        let runner = FakeRunner()
        let sync = FakeSync()
        runner.outputs = [
            output(listJSON(selected: nil, accounts: [("replacement", "a@example.com")]))
        ]
        assertFailure(.accountNotFound) {
            try orca(runner, sync: sync)
                .select(expectedID: "original", email: "a@example.com")
        }
        XCTAssertTrue(sync.calls.isEmpty)
        XCTAssertEqual(runner.calls.count, 1)
    }

    func testConfirmationRequiresMatchingIdentity() {
        let runner = FakeRunner()
        let sync = FakeSync()
        runner.outputs = [
            output(listJSON(selected: nil, accounts: [("id-new", "a@example.com")])),
            output(listJSON(selected: "id-new", accounts: [("id-new", "b@example.com")])),
        ]
        assertFailure(.confirmationMismatch) {
            try orca(runner, sync: sync)
                .select(expectedID: "id-new", email: "a@example.com")
        }
        XCTAssertEqual(sync.calls.count, 1)
    }

    func testAlreadySelectedStillRunsSync() throws {
        let runner = FakeRunner()
        let sync = FakeSync()
        runner.outputs = [
            output(listJSON(selected: "id-new", accounts: [("id-new", "a@example.com")])),
            output(listJSON(selected: "id-new", accounts: [("id-new", "a@example.com")])),
        ]
        let result = try orca(runner, sync: sync)
            .select(expectedID: "id-new", email: "a@example.com")
        XCTAssertEqual(result.selectedAccountId, "id-new")
        XCTAssertEqual(sync.calls.count, 1)
        XCTAssertEqual(runner.calls.count, 2)
    }

    // MARK: - Error masking

    func testSyncFailureKeepsSafeCLIMessageAndSkipsConfirmation() throws {
        let runner = FakeRunner()
        let sync = FakeSync()
        let message = "The saved Antigravity login belongs to a different account."
        sync.error = CswapCLI.Failure.command(message)
        runner.outputs = [
            output(listJSON(
                selected: "id-old",
                accounts: [(id: "id-new", email: "target@example.com")]
            )),
        ]

        XCTAssertThrowsError(
            try orca(runner, sync: sync)
                .select(expectedID: "id-new", email: "target@example.com")
        ) { error in
            XCTAssertEqual(error.localizedDescription, message)
        }
        XCTAssertEqual(runner.calls.count, 1, "no confirmation list after a sync failure")
    }

    func testUnknownSyncErrorUsesFixedSafeMessage() throws {
        struct SecretError: LocalizedError {
            var errorDescription: String? {
                "target@example.com id-new token=SEKRET"
            }
        }

        let runner = FakeRunner()
        let sync = FakeSync()
        sync.error = SecretError()
        runner.outputs = [
            output(listJSON(
                selected: "id-old",
                accounts: [(id: "id-new", email: "target@example.com")]
            )),
        ]

        XCTAssertThrowsError(
            try orca(runner, sync: sync)
                .select(expectedID: "id-new", email: "target@example.com")
        ) { error in
            let message = error.localizedDescription
            XCTAssertEqual(message, OrcaAccounts.Failure.syncFailed.errorDescription)
            XCTAssertFalse(message.contains("target@example.com"))
            XCTAssertFalse(message.contains("id-new"))
            XCTAssertFalse(message.contains("SEKRET"))
        }
        XCTAssertEqual(runner.calls.count, 1)
    }

    // MARK: - Orca state

    func testSnapshotDecodesSelectedActiveAndChatFlags() throws {
        let runner = FakeRunner()
        runner.outputs = [
            output(listJSON(
                selected: "id-a",
                active: "id-b",
                chatUsesAgy: false,
                chatAgySignedOut: true,
                accounts: [
                    (id: "id-a", email: "a@example.com"),
                    (id: "id-b", email: "b@example.com"),
                ]
            )),
        ]

        let snapshot = try orca(runner).list()

        XCTAssertEqual(snapshot.activeAccountId, "id-b")
        XCTAssertEqual(snapshot.chatAuth, .agySignedOut)
        XCTAssertTrue(snapshot.isSelected(id: "id-a"))
        XCTAssertFalse(snapshot.isSelected(id: "id-b"))
        XCTAssertEqual(snapshot.isActive(id: "id-b"), true)
        XCTAssertEqual(snapshot.isActive(id: "id-a"), false)
        XCTAssertTrue(snapshot.selectionDiffersFromActive(id: "id-a"))
        XCTAssertFalse(snapshot.selectionDiffersFromActive(id: "id-b"))
    }

    func testSnapshotKeepsOlderOrcaWithoutStateFlags() throws {
        let runner = FakeRunner()
        runner.outputs = [
            output(listJSON(selected: "id-a", accounts: [("id-a", "a@example.com")])),
        ]

        let snapshot = try orca(runner).list()

        XCTAssertNil(snapshot.activeAccountId)
        XCTAssertNil(snapshot.isActive(id: "id-a"))
        XCTAssertEqual(snapshot.chatAuth, .unknown)
        XCTAssertFalse(snapshot.selectionDiffersFromActive(id: "id-a"))
    }

    func testSnapshotChatAuthDistinguishesUnconfirmed() throws {
        let runner = FakeRunner()
        runner.outputs = [
            output(listJSON(
                selected: "id-a",
                chatUsesAgy: false,
                chatAgySignedOut: false,
                accounts: [("id-a", "a@example.com")]
            )),
            output(listJSON(
                selected: "id-a",
                chatUsesAgy: true,
                accounts: [("id-a", "a@example.com")]
            )),
        ]

        XCTAssertEqual(try orca(runner).list().chatAuth, .unconfirmed)
        XCTAssertEqual(try orca(runner).list().chatAuth, .usesAgy)
    }

    // MARK: - Cache and menu bar

    func testAntigravityDecodesExplicitCachedFlag() throws {
        let json = """
        {"accounts":[\
        {"email":"cached@example.com","active":false,"saved":true,"cached":true,\
        "usage":{"buckets":[]},"error":null},\
        {"email":"fresh@example.com","active":false,"saved":true,"cached":false,\
        "usage":{"buckets":[]},"error":null}]}
        """
        let list = try JSONDecoder().decode(
            AntigravityAccountList.self, from: Data(json.utf8)
        )

        XCTAssertEqual(list.accounts.map(\.cached), [true, false])
        XCTAssertTrue(list.accounts[0].showsCachedUsage)
        XCTAssertFalse(
            list.accounts[1].showsCachedUsage,
            "cached:false marks an inactive reading as current, so no cache note"
        )
    }

    func testAntigravityLegacyJSONWithoutCachedFlagKeepsInactiveRule() throws {
        let json = """
        {"accounts":[\
        {"email":"inactive@example.com","active":false,"saved":true,\
        "usage":{"buckets":[]},"error":null},\
        {"email":"active@example.com","active":true,"saved":true,\
        "usage":{"buckets":[]},"error":null}]}
        """
        let list = try JSONDecoder().decode(
            AntigravityAccountList.self, from: Data(json.utf8)
        )

        XCTAssertNil(list.accounts[0].cached)
        XCTAssertTrue(list.accounts[0].showsCachedUsage)
        XCTAssertNil(list.accounts[1].cached)
        XCTAssertFalse(list.accounts[1].showsCachedUsage)
    }

    func testAntigravityExplicitCachedReadingWinsOverActiveState() {
        let account = AntigravityAccount(
            email: "a@example.com", active: true, saved: true, cached: true,
            usage: usage("a@example.com"), error: nil
        )

        XCTAssertTrue(account.showsCachedUsage)
    }

    func testGeminiUsageDecodesFetchedAtForInactiveCache() throws {
        let json = """
        {"accounts":[{"email":"cached@example.com","active":false,"saved":true,\
        "usage":{"buckets":[{"modelId":"m","label":"Gemini","usedPercent":12.5}],\
        "fetchedAt":"2026-12-13T10:00:00Z"},"error":null}]}
        """
        let list = try JSONDecoder().decode(
            AntigravityAccountList.self, from: Data(json.utf8)
        )

        XCTAssertEqual(list.accounts.first?.usage?.fetchedAt, "2026-12-13T10:00:00Z")
        XCTAssertNotNil(list.accounts.first?.usage?.fetchedDate)
        XCTAssertFalse(list.accounts.first?.active ?? true)
    }

    func testMenuBarGeminiPrefersActiveOverInactiveSelectedCache() {
        let active = AntigravityAccount(
            email: "active@example.com", active: true, saved: true,
            usage: usage("active@example.com"), error: nil
        )
        let cached = AntigravityAccount(
            email: "selected@example.com", active: false, saved: true,
            usage: usage("selected@example.com"), error: nil
        )

        let preferred = UsageStore.preferredGeminiUsage(in: [cached, active])

        XCTAssertEqual(preferred?.email, "active@example.com")
    }

    func testMenuBarHidesInactiveCacheWhenNothingIsActive() {
        let cached = AntigravityAccount(
            email: "selected@example.com", active: false, saved: true,
            usage: usage("selected@example.com"), error: nil
        )

        let preferred = UsageStore.preferredGeminiUsage(in: [cached])

        XCTAssertNil(preferred)
    }

    private func usage(_ email: String) -> GeminiUsage {
        GeminiUsage(
            provider: "antigravity",
            email: email,
            plan: nil,
            projectId: nil,
            buckets: [],
            fetchedAt: "2026-12-13T10:00:00Z"
        )
    }
}
