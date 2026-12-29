//! PDF page rasterization through the system CoreGraphics PDF renderer.

use std::{ffi::CString, os::unix::ffi::OsStrExt, path::Path};

use anyhow::{Context as _, Result, ensure};
use image::RgbaImage;

use super::raster_size;

type Boolean = u8;
type PdfDocument = *mut std::ffi::c_void;
type PdfPage = *mut std::ffi::c_void;
type DataProvider = *mut std::ffi::c_void;
type Context = *mut std::ffi::c_void;
type ColorSpace = *mut std::ffi::c_void;

#[repr(C)]
#[derive(Clone, Copy)]
struct Point {
    x: f64,
    y: f64,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Size {
    width: f64,
    height: f64,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Rect {
    origin: Point,
    size: Size,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct AffineTransform {
    a: f64,
    b: f64,
    c: f64,
    d: f64,
    tx: f64,
    ty: f64,
}

#[link(name = "CoreGraphics", kind = "framework")]
unsafe extern "C" {
    fn CGDataProviderCreateWithFilename(filename: *const std::ffi::c_char) -> DataProvider;
    fn CGDataProviderRelease(provider: DataProvider);
    fn CGPDFDocumentCreateWithProvider(provider: DataProvider) -> PdfDocument;
    fn CGPDFDocumentRelease(document: PdfDocument);
    fn CGPDFDocumentGetNumberOfPages(document: PdfDocument) -> usize;
    fn CGPDFDocumentIsEncrypted(document: PdfDocument) -> Boolean;
    fn CGPDFDocumentIsUnlocked(document: PdfDocument) -> Boolean;
    fn CGPDFDocumentGetPage(document: PdfDocument, page: usize) -> PdfPage;
    fn CGPDFPageGetBoxRect(page: PdfPage, box_type: i32) -> Rect;
    fn CGPDFPageGetRotationAngle(page: PdfPage) -> i32;
    fn CGPDFPageGetDrawingTransform(
        page: PdfPage,
        box_type: i32,
        rect: Rect,
        rotate: i32,
        preserve_aspect_ratio: Boolean,
    ) -> AffineTransform;
    fn CGColorSpaceCreateDeviceRGB() -> ColorSpace;
    fn CGColorSpaceRelease(color_space: ColorSpace);
    fn CGBitmapContextCreate(
        data: *mut std::ffi::c_void,
        width: usize,
        height: usize,
        bits_per_component: usize,
        bytes_per_row: usize,
        color_space: ColorSpace,
        bitmap_info: u32,
    ) -> Context;
    fn CGContextRelease(context: Context);
    fn CGContextConcatCTM(context: Context, transform: AffineTransform);
    fn CGContextDrawPDFPage(context: Context, page: PdfPage);
}

const PDF_CROP_BOX: i32 = 1;
const RGBA_PREMULTIPLIED_BIG_ENDIAN: u32 = 0x4001;

struct Document(PdfDocument);

impl Drop for Document {
    fn drop(&mut self) {
        unsafe { CGPDFDocumentRelease(self.0) }
    }
}

fn open(path: &Path) -> Result<Document> {
    let path = CString::new(path.as_os_str().as_bytes()).context("PDF 路径包含无效字符")?;
    let provider = unsafe { CGDataProviderCreateWithFilename(path.as_ptr()) };
    ensure!(!provider.is_null(), "无法打开 PDF 文件");
    let document = unsafe { CGPDFDocumentCreateWithProvider(provider) };
    unsafe { CGDataProviderRelease(provider) };
    ensure!(!document.is_null(), "文件不是有效的 PDF");
    let document = Document(document);
    ensure!(
        unsafe {
            CGPDFDocumentIsEncrypted(document.0) == 0 || CGPDFDocumentIsUnlocked(document.0) != 0
        },
        "PDF 已加密，无法读取页面"
    );
    ensure!(
        unsafe { CGPDFDocumentGetNumberOfPages(document.0) > 0 },
        "PDF 不包含页面"
    );
    Ok(document)
}

pub(crate) fn page_count(path: &Path) -> Result<u32> {
    let document = open(path)?;
    u32::try_from(unsafe { CGPDFDocumentGetNumberOfPages(document.0) })
        .context("PDF 页面数量超出支持范围")
}

pub(crate) fn render(path: &Path, page_number: u32) -> Result<RgbaImage> {
    let document = open(path)?;
    let count = unsafe { CGPDFDocumentGetNumberOfPages(document.0) };
    ensure!(
        page_number > 0 && page_number as usize <= count,
        "PDF 页码超出范围（1–{count}）"
    );
    let page = unsafe { CGPDFDocumentGetPage(document.0, page_number as usize) };
    ensure!(!page.is_null(), "无法读取 PDF 页面 {page_number}");
    let bounds = unsafe { CGPDFPageGetBoxRect(page, PDF_CROP_BOX) };
    let rotation = unsafe { CGPDFPageGetRotationAngle(page) }.rem_euclid(360);
    let (width, height) = if rotation % 180 == 90 {
        raster_size(bounds.size.height, bounds.size.width)?
    } else {
        raster_size(bounds.size.width, bounds.size.height)?
    };
    // raster_size bounds the buffer to MAX_PIXELS. Opaque white stays
    // opaque after drawing, so premultiplied RGBA can be used directly.
    let stride = width as usize * 4;
    let mut pixels = vec![255_u8; stride * height as usize];
    let color_space = unsafe { CGColorSpaceCreateDeviceRGB() };
    ensure!(!color_space.is_null(), "无法创建 PDF 颜色空间");
    let context = unsafe {
        CGBitmapContextCreate(
            pixels.as_mut_ptr().cast(),
            width as usize,
            height as usize,
            8,
            stride,
            color_space,
            RGBA_PREMULTIPLIED_BIG_ENDIAN,
        )
    };
    unsafe { CGColorSpaceRelease(color_space) };
    ensure!(!context.is_null(), "无法创建 PDF 页面图像");
    // The document owns the page. Keep it and the pixel buffer alive
    // until CoreGraphics finishes drawing and releases the context.
    unsafe {
        let transform = CGPDFPageGetDrawingTransform(
            page,
            PDF_CROP_BOX,
            Rect {
                origin: Point { x: 0.0, y: 0.0 },
                size: Size {
                    width: width as f64,
                    height: height as f64,
                },
            },
            0,
            1,
        );
        CGContextConcatCTM(context, transform);
        CGContextDrawPDFPage(context, page);
        CGContextRelease(context);
    }
    RgbaImage::from_raw(width, height, pixels).context("无法构建 PDF 页面图像")
}
