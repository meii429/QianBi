use std::path::Path;

use anyhow::{Context, Result, ensure};
use image::RgbaImage;
use windows::{
    Data::Pdf::{PdfDocument, PdfPageRenderOptions},
    Storage::{
        StorageFile,
        Streams::{Buffer, DataReader, InMemoryRandomAccessStream, InputStreamOptions},
    },
    UI::Color,
    Win32::{
        Foundation::ERROR_WRONG_PASSWORD,
        System::WinRT::{RO_INIT_MULTITHREADED, RoInitialize, RoUninitialize},
    },
    core::HSTRING,
};

// egui's file picker can leave the UI thread in an STA. Keep blocking
// WinRT calls in their own MTA and release the document before leaving it.
fn with_pdf<T: Send>(
    path: &Path,
    read: impl FnOnce(&PdfDocument, u32) -> Result<T> + Send,
) -> Result<T> {
    std::thread::scope(|scope| {
        scope
            .spawn(move || {
                unsafe { RoInitialize(RO_INIT_MULTITHREADED) }?;
                let result = open(path).and_then(|doc| {
                    let count = doc.PageCount()?;
                    ensure!(count > 0, "PDF 不包含可显示的页面");
                    read(&doc, count)
                });
                // SAFETY: the matching initialization succeeded on this thread.
                unsafe { RoUninitialize() };
                result
            })
            .join()
            .map_err(|_| anyhow::anyhow!("PDF 渲染线程异常"))?
    })
}

fn open(path: &Path) -> Result<PdfDocument> {
    let absolute = std::path::absolute(path)?;
    let file = StorageFile::GetFileFromPathAsync(&HSTRING::from(absolute.as_path()))?
        .get()
        .context("无法打开 PDF 文件")?;
    PdfDocument::LoadFromFileAsync(&file)?
        .get()
        .map_err(|error| {
            if error.code() == ERROR_WRONG_PASSWORD.to_hresult() {
                anyhow::anyhow!("PDF 需要密码，请选择已解锁的文件")
            } else {
                anyhow::anyhow!("无法读取 PDF，请检查文件是否损坏（{}）", error.code())
            }
        })
}

pub(crate) fn page_count(path: &Path) -> Result<u32> {
    with_pdf(path, |_, count| Ok(count))
}

pub(crate) fn render(path: &Path, number: u32) -> Result<RgbaImage> {
    with_pdf(path, |document, count| {
        ensure!(
            (1..=count).contains(&number),
            "PDF 页码超出范围（1–{count}）"
        );
        let page = document.GetPage(number - 1)?;
        let size = page.Size()?;
        // Windows reports DIPs (96/inch), while PDF points are 72/inch.
        let (width, height) =
            super::raster_size(f64::from(size.Width) * 0.75, f64::from(size.Height) * 0.75)?;
        let options = PdfPageRenderOptions::new()?;
        options.SetDestinationWidth(width)?;
        options.SetDestinationHeight(height)?;
        options.SetIsIgnoringHighContrast(true)?;
        options.SetBackgroundColor(Color {
            A: 255,
            R: 255,
            G: 255,
            B: 255,
        })?;
        let stream = InMemoryRandomAccessStream::new()?;
        page.RenderWithOptionsToStreamAsync(&stream, &options)?
            .get()
            .context("无法渲染 PDF 页面")?;
        page.Close()?;
        let length = u32::try_from(stream.Size()?)?;
        stream.Seek(0)?;
        let buffer = stream
            .ReadAsync(&Buffer::Create(length)?, length, InputStreamOptions::None)?
            .get()?;
        let mut bytes = vec![0; length as usize];
        DataReader::FromBuffer(&buffer)?.ReadBytes(&mut bytes)?;
        let image = image::load_from_memory(&bytes).context("无法解码 PDF 页面图像")?;
        Ok(image.into_rgba8())
    })
}
