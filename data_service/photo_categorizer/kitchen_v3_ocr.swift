import Foundation
import Vision

var output: [String: [String]] = [:]
for path in CommandLine.arguments.dropFirst() {
    let url = URL(fileURLWithPath: path)
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    let handler = VNImageRequestHandler(url: url, options: [:])
    do {
        try handler.perform([request])
        output[url.deletingPathExtension().lastPathComponent] =
            (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    } catch {
        fputs("OCR failed for \(url.lastPathComponent): \(error.localizedDescription)\n", stderr)
    }
}
let data = try JSONSerialization.data(withJSONObject: output, options: [.prettyPrinted, .sortedKeys])
FileHandle.standardOutput.write(data)
