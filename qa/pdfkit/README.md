# Local PDFKit renderer

On macOS, build the optional renderer with the installed Swift toolchain:

```bash
mkdir -p qa/pdfkit/build
CLANG_MODULE_CACHE_PATH="$PWD/qa/pdfkit/build/clang-cache" \
SWIFT_MODULECACHE_PATH="$PWD/qa/pdfkit/build/swift-cache" \
swiftc -O qa/pdfkit/render.swift -o qa/pdfkit/build/pdfkit-render
```

The release matrix and corpus runner use the executable only when PDFKit is explicitly selected.
The binary stays in the ignored `qa/pdfkit/build/` directory. The adapter runs it inside the same
bounded render worker used for other local engines. This exercises PDFKit's page drawing API;
Preview's user interface still requires manual qualification.
