// 가짜 CLI로 통합 snapshot 계약과 개별 명령 fallback을 검증하는 시험

import XCTest
@testable import CswapBar

final class SnapshotContractTests: XCTestCase {

    // MARK: - Fixtures

    private let external = CswapCLI.Invocation(
        executable: "/tmp/cswap-fake-a",
        leadingArguments: [],
        isBundled: false
    )

    private final class FakeRunner {
        struct Call {
            let arguments: [String]
            let timeout: TimeInterval
        }

        private(set) var calls: [Call] = []
        var respond: ([String]) throws -> CswapCLI.Output = { _ in
            CswapCLI.Output(status: 1, stdout: Data(), stderr: "")
        }

        func run(
            _ invocation: CswapCLI.Invocation,
            _ arguments: [String],
            _ timeout: TimeInterval
        ) throws -> CswapCLI.Output {
            calls.append(Call(arguments: arguments, timeout: timeout))
            return try respond(arguments)
        }

        var snapshotCalls: Int { calls.filter { $0.arguments.first == "snapshot" }.count }
        var individualCalls: Int { calls.filter { $0.arguments.first != "snapshot" }.count }
    }

    private let sampleData: [String: String] = [
        "claude": #"{"accounts":[],"activeAccountNumber":null}"#,
        "chatgpt": #"{"limits":[]}"#,
        "antigravity": #"{"accounts":[]}"#,
    ]

    private func providerNames(in arguments: [String]) -> [String] {
        guard let index = arguments.firstIndex(of: "--providers"),
              index + 1 < arguments.count else { return [] }
        return arguments[index + 1].split(separator: ",").map(String.init)
    }

    private func envelope(_ results: [String: String], version: Int = 1) -> Data {
        let body = results.map { "\"\($0.key)\": \($0.value)" }.joined(separator: ",")
        return Data("{\"version\":\(version),\"results\":{\(body)}}".utf8)
    }

    private func ok(_ data: String, schedule: String? = nil) -> String {
        var fields = ["\"ok\":true", "\"data\":\(data)"]
        if let schedule { fields.append("\"schedule\":\(schedule)") }
        return "{\(fields.joined(separator: ","))}"
    }

    private func failed(_ code: String, _ message: String) -> String {
        "{\"ok\":false,\"error\":{\"code\":\"\(code)\",\"message\":\"\(message)\"}}"
    }

    private func succeeded(
        _ result: Result<ProviderPayload, Error>?
    ) -> ProviderPayload? {
        guard let result, case .success(let payload) = result else { return nil }
        return payload
    }

    private func failureText(
        _ result: Result<ProviderPayload, Error>?
    ) -> String? {
        guard let result, case .failure(let error) = result else { return nil }
        return error.localizedDescription
    }

    private func stdout(_ json: String) -> Data { Data(json.utf8) }

    private func unsupportedOutput(_ command: String = "snapshot") -> CswapCLI.Output {
        CswapCLI.Output(
            status: 2,
            stdout: Data(),
            stderr: "error: unrecognized arguments: \(command) --json"
        )
    }

    // MARK: - Envelope contract

    func testEveryProviderCombinationUsesOneSnapshotCall() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] arguments in
            let names = self.providerNames(in: arguments)
            let results = Dictionary(uniqueKeysWithValues: names.map {
                ($0, self.ok(self.sampleData[$0]!))
            })
            return CswapCLI.Output(
                status: 0, stdout: self.envelope(results), stderr: ""
            )
        }

        for mask in 1...7 {
            let providers = Provider.allCases.enumerated()
                .filter { mask & (1 << $0.offset) != 0 }
                .map(\.element)
            let cache = CswapCLI.SnapshotCapabilityCache()
            let results = CswapCLI.snapshot(
                providers, invocation: external, cache: cache, runner: runner.run
            )

            XCTAssertEqual(results.count, providers.count)
            for provider in providers {
                XCTAssertNotNil(succeeded(results[provider]), "\(provider)")
            }
        }

        XCTAssertEqual(runner.calls.count, 7)
        XCTAssertEqual(runner.snapshotCalls, 7)
        XCTAssertEqual(runner.individualCalls, 0)
        XCTAssertEqual(
            providerNames(in: runner.calls.last!.arguments),
            ["claude", "chatgpt", "antigravity"]
        )
    }

    func testSnapshotTimeoutAddsPerServiceLimitsAndRecoveryMargin() {
        XCTAssertEqual(CswapCLI.snapshotTimeout(for: [.claude]), 95)
        XCTAssertEqual(CswapCLI.snapshotTimeout(for: [.chatgpt]), 35)
        XCTAssertEqual(CswapCLI.snapshotTimeout(for: [.antigravity]), 140)
        XCTAssertEqual(
            CswapCLI.snapshotTimeout(for: [.claude, .chatgpt, .antigravity]),
            260
        )
    }

    func testPartialFailureKeepsOtherProviders() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] _ in
            var results = self.sampleData.mapValues { self.ok($0) }
            results["chatgpt"] = self.failed("timeout", "Timed out")
            return CswapCLI.Output(
                status: 0, stdout: self.envelope(results), stderr: ""
            )
        }

        let results = CswapCLI.snapshot(
            Provider.allCases,
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: runner.run
        )

        XCTAssertNotNil(succeeded(results[.claude]))
        XCTAssertEqual(failureText(results[.chatgpt]), "Timed out")
        XCTAssertNotNil(succeeded(results[.antigravity]))
        XCTAssertEqual(runner.snapshotCalls, 1)
        XCTAssertEqual(runner.individualCalls, 0)
    }

    func testBrokenItemFailsOnlyThatProvider() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] _ in
            var results = self.sampleData.mapValues { self.ok($0) }
            results["chatgpt"] = self.ok(#"{"limits":"not-an-array"}"#)
            return CswapCLI.Output(
                status: 0, stdout: self.envelope(results), stderr: ""
            )
        }

        let results = CswapCLI.snapshot(
            Provider.allCases,
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: runner.run
        )

        XCTAssertNotNil(succeeded(results[.claude]))
        XCTAssertEqual(
            failureText(results[.chatgpt]),
            "cswap returned an invalid chatgpt result."
        )
        XCTAssertNotNil(succeeded(results[.antigravity]))
    }

    func testMissingResultFailsOnlyThatProvider() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] _ in
            let results = ["claude": self.ok(self.sampleData["claude"]!)]
            return CswapCLI.Output(
                status: 0, stdout: self.envelope(results), stderr: ""
            )
        }

        let results = CswapCLI.snapshot(
            [.claude, .chatgpt],
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: runner.run
        )

        XCTAssertNotNil(succeeded(results[.claude]))
        XCTAssertEqual(
            failureText(results[.chatgpt]),
            "cswap returned no result for chatgpt."
        )
    }

    func testUnsupportedEnvelopeVersionFailsEveryRequestedProvider() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] _ in
            CswapCLI.Output(
                status: 0, stdout: self.envelope([:], version: 2), stderr: ""
            )
        }

        let results = CswapCLI.snapshot(
            [.claude, .chatgpt],
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: runner.run
        )

        XCTAssertEqual(
            failureText(results[.claude]),
            "cswap returned an unsupported snapshot version."
        )
        XCTAssertEqual(
            failureText(results[.chatgpt]),
            "cswap returned an unsupported snapshot version."
        )
        XCTAssertEqual(runner.snapshotCalls, 1)
        XCTAssertEqual(runner.individualCalls, 0)
    }

    func testProviderErrorRedactsEmail() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] _ in
            let results = [
                "claude": self.failed("unavailable", "Failed for alice@example.com private-value")
            ]
            return CswapCLI.Output(
                status: 0, stdout: self.envelope(results), stderr: ""
            )
        }

        let results = CswapCLI.snapshot(
            [.claude],
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: runner.run
        )

        XCTAssertEqual(failureText(results[.claude]), "Usage unavailable")
    }

    func testClaudeScheduleTravelsBesideData() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] _ in
            let results = [
                "claude": self.ok(
                    self.sampleData["claude"]!,
                    schedule: #"{"urgent":true,"retryNotBefore":1234567890}"#
                )
            ]
            return CswapCLI.Output(
                status: 0, stdout: self.envelope(results), stderr: ""
            )
        }

        let results = CswapCLI.snapshot(
            [.claude],
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: runner.run
        )

        guard case .claude(let list)? = succeeded(results[.claude]) else {
            return XCTFail("expected a Claude payload")
        }
        XCTAssertEqual(list.schedule?.urgent, true)
        XCTAssertEqual(list.schedule?.retryNotBefore, 1_234_567_890)
    }

    // MARK: - Fallback policy

    func testExplicitSnapshotRejectionFallsBackOncePerExecutable() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] arguments in
            if arguments.first == "snapshot" { return self.unsupportedOutput() }
            switch arguments.first {
            case "list":
                return CswapCLI.Output(
                    status: 0, stdout: self.stdout(self.sampleData["claude"]!), stderr: ""
                )
            case "chatgpt":
                return CswapCLI.Output(
                    status: 0, stdout: self.stdout(self.sampleData["chatgpt"]!), stderr: ""
                )
            case "antigravity":
                return CswapCLI.Output(
                    status: 0, stdout: self.stdout(self.sampleData["antigravity"]!), stderr: ""
                )
            default:
                XCTFail("unexpected individual command \(arguments)")
                return CswapCLI.Output(status: 1, stdout: Data(), stderr: "")
            }
        }

        let cache = CswapCLI.SnapshotCapabilityCache()
        let first = CswapCLI.snapshot(
            Provider.allCases, invocation: external, cache: cache, runner: runner.run
        )
        for provider in Provider.allCases {
            XCTAssertNotNil(succeeded(first[provider]), "\(provider)")
        }
        XCTAssertEqual(runner.snapshotCalls, 1)
        XCTAssertEqual(runner.individualCalls, 3)

        // The same executable is not probed again on the next deadline.
        let second = CswapCLI.snapshot(
            Provider.allCases, invocation: external, cache: cache, runner: runner.run
        )
        for provider in Provider.allCases {
            XCTAssertNotNil(succeeded(second[provider]), "\(provider)")
        }
        XCTAssertEqual(runner.snapshotCalls, 1)
        XCTAssertEqual(runner.individualCalls, 6)

        cache.recordVersion("2.0", for: external)
        _ = CswapCLI.snapshot([.claude], invocation: external, cache: cache, runner: runner.run)
        XCTAssertEqual(runner.snapshotCalls, 2)

        // A different executable (a changed path) is checked once more.
        let other = CswapCLI.Invocation(
            executable: "/tmp/cswap-fake-b", leadingArguments: [], isBundled: false
        )
        _ = CswapCLI.snapshot(
            Provider.allCases, invocation: other, cache: cache, runner: runner.run
        )
        XCTAssertEqual(runner.snapshotCalls, 3)
    }

    func testLegacyAntigravityListUsesSingleGeminiLookup() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] arguments in
            if arguments.first == "snapshot" { return self.unsupportedOutput() }
            if arguments.first == "antigravity" { return self.unsupportedOutput("list") }
            if arguments.first == "gemini" {
                return CswapCLI.Output(
                    status: 0,
                    stdout: self.stdout(
                        #"{"provider":"gemini","email":"old@example.com","buckets":[]}"#
                    ),
                    stderr: ""
                )
            }
            return CswapCLI.Output(status: 1, stdout: Data(), stderr: "")
        }

        let results = CswapCLI.snapshot(
            [.antigravity],
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: runner.run
        )

        guard case .antigravity(let list)? = succeeded(results[.antigravity]) else {
            return XCTFail("expected the legacy Gemini payload")
        }
        XCTAssertEqual(list.accounts.count, 1)
        XCTAssertEqual(list.accounts.first?.email, "old@example.com")
        XCTAssertEqual(list.accounts.first?.active, true)
        XCTAssertEqual(list.accounts.first?.saved, false)
        XCTAssertTrue(
            list.accounts.first?.error?.contains("update claude-swap") == true
        )
    }

    func testFallbackIndividualErrorHidesStderrAndEmail() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] arguments in
            if arguments.first == "snapshot" { return self.unsupportedOutput() }
            return CswapCLI.Output(
                status: 1,
                stdout: Data(),
                stderr: "Error: alice@example.com could not be read"
            )
        }

        let results = CswapCLI.snapshot(
            [.claude],
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: runner.run
        )

        XCTAssertEqual(
            failureText(results[.claude]),
            "cswap exited with status 1."
        )
        XCTAssertFalse(
            (failureText(results[.claude]) ?? "").contains("alice@example.com")
        )
    }

    func testUnsupportedLegacyLookupGuidesAnUpdate() {
        let runner = FakeRunner()
        runner.respond = { [unowned self] arguments in
            if arguments.first == "snapshot" { return self.unsupportedOutput() }
            if arguments.first == "antigravity" { return self.unsupportedOutput("list") }
            if arguments.first == "gemini" { return self.unsupportedOutput("gemini") }
            return CswapCLI.Output(status: 1, stdout: Data(), stderr: "")
        }

        let results = CswapCLI.snapshot(
            [.antigravity],
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: runner.run
        )

        let text = failureText(results[.antigravity]) ?? ""
        XCTAssertTrue(text.contains("multiple Antigravity accounts"))
        XCTAssertTrue(text.contains("update claude-swap"))
    }

    func testUnknownOptionIsNotAnUnsupportedCommand() {
        let runner = FakeRunner()
        runner.respond = { _ in self.unsupportedOutput("--bad-option") }
        _ = CswapCLI.snapshot([.claude], invocation: external,
                              cache: .init(), runner: runner.run)
        XCTAssertEqual(runner.individualCalls, 0)
    }

    func testScalarDataFailsLocally() {
        let results = SnapshotDecoder.decode(envelope([
            "claude": ok("42"), "chatgpt": ok(sampleData["chatgpt"]!)
        ]), requested: [.claude, .chatgpt])
        XCTAssertNotNil(failureText(results[.claude]))
        XCTAssertNotNil(succeeded(results[.chatgpt]))
    }

    func testOrdinaryErrorAndTimeoutDoNotFallBack() {
        let runner = FakeRunner()
        runner.respond = { _ in
            CswapCLI.Output(
                status: 1,
                stdout: Data(),
                stderr: "Error: network down for alice@example.com"
            )
        }

        let cache = CswapCLI.SnapshotCapabilityCache()
        let failedResults = CswapCLI.snapshot(
            Provider.allCases, invocation: external, cache: cache, runner: runner.run
        )
        for provider in Provider.allCases {
            XCTAssertEqual(
                failureText(failedResults[provider]),
                "cswap exited with status 1."
            )
        }
        XCTAssertEqual(runner.snapshotCalls, 1)
        XCTAssertEqual(runner.individualCalls, 0)

        // An ordinary failure must not be remembered as "unsupported".
        _ = CswapCLI.snapshot(
            Provider.allCases, invocation: external, cache: cache, runner: runner.run
        )
        XCTAssertEqual(runner.snapshotCalls, 2)
        XCTAssertEqual(runner.individualCalls, 0)

        let timeoutRunner = FakeRunner()
        timeoutRunner.respond = { _ in throw CswapCLI.Failure.timedOut }
        let timedOut = CswapCLI.snapshot(
            Provider.allCases,
            invocation: external,
            cache: CswapCLI.SnapshotCapabilityCache(),
            runner: timeoutRunner.run
        )
        for provider in Provider.allCases {
            XCTAssertEqual(
                failureText(timedOut[provider]),
                "cswap did not answer in time."
            )
        }
        XCTAssertEqual(timeoutRunner.snapshotCalls, 1)
        XCTAssertEqual(timeoutRunner.individualCalls, 0)
    }
}
