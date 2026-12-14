import AppKit
import Foundation

if CommandLine.arguments.contains("--self-test") {
    let ok = runAudioSelfTest() && runUpdateSelfTest() && runExportSelfTest()
    exit(ok ? 0 : 1)
}

if CommandLine.arguments.contains("--test-auto-update") {
    let ok = runAutoUpdateE2E()
    exit(ok ? 0 : 1)
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
