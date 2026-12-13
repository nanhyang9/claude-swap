// 임시 가짜 실행 파일로 파이프 배출과 시간초과 정리를 검증하는 시험

import Darwin
import XCTest
@testable import CswapBar

final class CLIProcessTests: XCTestCase {

    private func makeScript(_ body: String) throws -> URL {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("cswap-test-\(UUID().uuidString).sh")
        try body.write(to: url, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o700], ofItemAtPath: url.path
        )
        return url
    }

    func testLargeStdoutAndStderrAreDrainedTogether() throws {
        let script = try makeScript("""
        #!/bin/sh
        awk 'BEGIN { for (i = 0; i < 20000; i++) { print "stdout line"; print "stderr line" > "/dev/stderr" } }'
        """)
        defer { try? FileManager.default.removeItem(at: script) }

        let output = try CswapCLI.run(
            executable: script.path, arguments: [], timeout: 20
        )

        XCTAssertEqual(output.status, 0)
        XCTAssertEqual(
            String(decoding: output.stdout, as: UTF8.self)
                .split(separator: "\n").count,
            20000
        )
        XCTAssertEqual(
            output.stderr.split(separator: "\n").count,
            20000
        )
    }

    func testClosedPipesDoNotDisableTimeout() throws {
        let script = try makeScript("""
        #!/bin/sh
        exec >/dev/null 2>&1
        exec sleep 2
        """)
        defer { try? FileManager.default.removeItem(at: script) }
        XCTAssertThrowsError(try CswapCLI.run(executable: script.path, arguments: [], timeout: 0.2))
    }

    func testTimeoutKillsChildAndReleasesPipes() throws {
        let pidFile = FileManager.default.temporaryDirectory
            .appendingPathComponent("cswap-test-\(UUID().uuidString).pid")
        let script = try makeScript("""
        #!/bin/sh
        echo $$ > "\(pidFile.path)"
        exec sleep 30
        """)
        defer {
            try? FileManager.default.removeItem(at: script)
            try? FileManager.default.removeItem(at: pidFile)
        }

        XCTAssertThrowsError(
            try CswapCLI.run(executable: script.path, arguments: [], timeout: 0.2)
        ) { error in
            XCTAssertEqual(
                (error as? CswapCLI.Failure)?.errorDescription,
                CswapCLI.Failure.timedOut.errorDescription
            )
        }

        let text = try String(contentsOf: pidFile, encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard let pid = pid_t(text) else {
            return XCTFail("the fake CLI did not write its PID")
        }

        var stillAlive = true
        for _ in 0..<40 {
            if kill(pid, 0) != 0 {
                stillAlive = false
                break
            }
            Thread.sleep(forTimeInterval: 0.05)
        }
        XCTAssertFalse(stillAlive, "a timed-out child was left running")
    }
}
