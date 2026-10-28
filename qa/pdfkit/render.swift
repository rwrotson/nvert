import CoreGraphics
import Foundation
import ImageIO
import PDFKit

func fail(_ message: String) -> Never {
  FileHandle.standardError.write(Data((message + "\n").utf8))
  exit(1)
}

let arguments = CommandLine.arguments
guard arguments.count == 6,
  let pageIndex = Int(arguments[2]),
  let dpi = Int(arguments[3]),
  pageIndex >= 0,
  dpi > 0
else {
  fail("usage: pdfkit-render INPUT PAGE DPI OUTPUT.png METADATA.json")
}

let source = URL(fileURLWithPath: arguments[1])
guard let document = PDFDocument(url: source),
  let page = document.page(at: pageIndex)
else {
  fail("PDFKit could not open the requested page")
}
page.displaysAnnotations = true
let bounds = page.bounds(for: .cropBox)
let quarterTurn = page.rotation % 180 != 0
let scale = CGFloat(dpi) / 72
let width = Int(ceil((quarterTurn ? bounds.height : bounds.width) * scale))
let height = Int(ceil((quarterTurn ? bounds.width : bounds.height) * scale))
guard width > 0, height > 0,
  let context = CGContext(
    data: nil,
    width: width,
    height: height,
    bitsPerComponent: 8,
    bytesPerRow: 0,
    space: CGColorSpaceCreateDeviceRGB(),
    bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
  )
else {
  fail("PDFKit could not allocate an RGBA page")
}

context.scaleBy(x: scale, y: scale)
// draw(with:to:) already moves the box origin to (0, 0) and applies the page rotation.
page.draw(with: .cropBox, to: context)
guard let image = context.makeImage() else {
  fail("PDFKit did not produce an image")
}
let output = URL(fileURLWithPath: arguments[4])
guard
  let destination = CGImageDestinationCreateWithURL(
    output as CFURL, "public.png" as CFString, 1, nil)
else {
  fail("PDFKit could not create the PNG destination")
}
CGImageDestinationAddImage(destination, image, nil)
guard CGImageDestinationFinalize(destination) else {
  fail("PDFKit could not write the PNG")
}

let version =
  Bundle(identifier: "com.apple.PDFKit")?.infoDictionary?["CFBundleVersion"] as? String ?? "unknown"
let metadata: [String: Any] = [
  "pageCount": document.pageCount,
  "pdfkitVersion": version,
  "macOSVersion": ProcessInfo.processInfo.operatingSystemVersionString,
]
let data = try JSONSerialization.data(withJSONObject: metadata, options: [.sortedKeys])
try data.write(to: URL(fileURLWithPath: arguments[5]))
