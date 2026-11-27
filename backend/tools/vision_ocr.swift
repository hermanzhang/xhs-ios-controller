import AppKit
import Foundation
import Vision

struct OCRBlock: Codable {
    let text: String
    let x: Double
    let y: Double
    let w: Double
    let h: Double
}

func runOCR(imagePath: String) {
    guard let image = NSImage(contentsOfFile: imagePath),
          let cgImage = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        fputs("Failed to load image: \(imagePath)\n", stderr)
        exit(1)
    }

    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.recognitionLanguages = ["zh-Hans", "en-US"]

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        fputs("Vision OCR failed: \(error)\n", stderr)
        exit(1)
    }

    var blocks: [OCRBlock] = []
    if let observations = request.results {
        for obs in observations {
            guard let top = obs.topCandidates(1).first else { continue }
            let box = obs.boundingBox
            // Vision boundingBox uses bottom-left origin; convert to top-left normalized coordinates
            let topLeftY = 1.0 - box.origin.y - box.size.height
            blocks.append(
                OCRBlock(
                    text: top.string,
                    x: box.origin.x,
                    y: max(0.0, topLeftY),
                    w: box.size.width,
                    h: box.size.height
                )
            )
        }
    }

    let encoder = JSONEncoder()
    encoder.outputFormatting = [.withoutEscapingSlashes]
    if let data = try? encoder.encode(blocks), let out = String(data: data, encoding: .utf8) {
        print(out)
    } else {
        print("[]")
    }
}

if CommandLine.arguments.count < 2 {
    fputs("Usage: vision_ocr <image_path>\n", stderr)
    exit(1)
}
runOCR(imagePath: CommandLine.arguments[1])
