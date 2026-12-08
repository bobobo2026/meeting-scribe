import AppKit
import Foundation

if CommandLine.arguments.contains("--self-test") {
    let ok = runAudioSelfTest()
    exit(ok ? 0 : 1)
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
