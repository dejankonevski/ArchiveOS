import AppKit
import PDFKit
import Vision
import Foundation

struct PageResult: Codable {
    let page: Int
    let text: String
    let source: String
}

struct OCRResult: Codable {
    let text: String
    let pages: [PageResult]
    let source: String
}

func readFileData(_ path: String) -> Data {
    let url = URL(fileURLWithPath: path)
    return try! Data(contentsOf: url)
}

func normalize(_ text: String) -> String {
    return text
        .replacingOccurrences(of: "\r", with: "\n")
        .replacingOccurrences(of: "\n{3,}", with: "\n\n", options: .regularExpression)
        .trimmingCharacters(in: .whitespacesAndNewlines)
}

func extractEmbeddedText(from pdf: PDFDocument) -> [PageResult] {
    var results: [PageResult] = []
    for index in 0..<pdf.pageCount {
        guard let page = pdf.page(at: index) else { continue }
        let text = normalize(page.string ?? "")
        if !text.isEmpty {
            results.append(PageResult(page: index + 1, text: text, source: "embedded"))
        }
    }
    return results
}

func pageImage(from page: PDFPage) -> CGImage? {
    let size = NSSize(width: 1800, height: 2400)
    let image = page.thumbnail(of: size, for: .mediaBox)
    var rect = CGRect(origin: .zero, size: image.size)
    return image.cgImage(forProposedRect: &rect, context: nil, hints: nil)
}

func recognize(image: CGImage) -> String {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.recognitionLanguages = ["en-US", "el-GR", "mk-MK", "bg-BG"]

    let handler = VNImageRequestHandler(cgImage: image, options: [:])
    do {
        try handler.perform([request])
    } catch {
        return ""
    }

    guard let observations = request.results as? [VNRecognizedTextObservation] else { return "" }
    let lines = observations.compactMap { observation in
        observation.topCandidates(1).first?.string
    }
    return normalize(lines.joined(separator: "\n"))
}

func ocrPDF(_ path: String) -> OCRResult {
    guard let pdf = PDFDocument(url: URL(fileURLWithPath: path)) else {
        return OCRResult(text: "", pages: [], source: "unreadable")
    }

    var pages: [PageResult] = extractEmbeddedText(from: pdf)
    var combined = pages.map { $0.text }.joined(separator: "\n\n")

    for index in 0..<pdf.pageCount {
        guard let page = pdf.page(at: index) else { continue }
        let existing = pages.first(where: { $0.page == index + 1 })?.text ?? ""
        if !existing.isEmpty { continue }
        guard let image = pageImage(from: page) else { continue }
        let text = recognize(image: image)
        if !text.isEmpty {
            pages.append(PageResult(page: index + 1, text: text, source: "vision"))
            combined += (combined.isEmpty ? "" : "\n\n") + text
        }
    }

    pages.sort { $0.page < $1.page }
    return OCRResult(text: normalize(combined), pages: pages, source: pages.contains(where: { $0.source == "vision" }) ? "vision+pdfkit" : "pdfkit")
}

func ocrImage(_ path: String) -> OCRResult {
    guard let image = NSImage(contentsOfFile: path), let cgImage = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        return OCRResult(text: "", pages: [], source: "unreadable")
    }
    let text = recognize(image: cgImage)
    return OCRResult(text: text, pages: [PageResult(page: 1, text: text, source: "vision")], source: "vision")
}

let args = CommandLine.arguments
guard args.count >= 2 else {
    fputs("usage: ocr.swift <file>\n", stderr)
    exit(1)
}

let path = args[1]
let ext = URL(fileURLWithPath: path).pathExtension.lowercased()
let result: OCRResult
if ext == "pdf" {
    result = ocrPDF(path)
} else {
    result = ocrImage(path)
}

let encoder = JSONEncoder()
encoder.outputFormatting = [.sortedKeys]
let data = try! encoder.encode(result)
FileHandle.standardOutput.write(data)
