// winact-native 0.1.0 — optional native sidecar for winact-mcp.
// stdio JSON-RPC server + shared-memory frame channel backed by Windows Graphics
// Capture (WGC) and DXGI Desktop Duplication. Windows-only. Sole writer of the
// named shared-memory frame section.
//
// TRANSPORT (stdio): each message = 4-byte LE length prefix + UTF-8 JSON.
//   requests on stdin, responses on stdout. Read until stdin EOF, then exit 0.
//   All diagnostics go to stderr only.

use std::cell::Cell;
use std::io::Write;

use std::sync::atomic::{fence, Ordering};
use std::sync::{Arc, Condvar, Mutex, Once};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::framing::{read_message, write_message};

use windows::core::Interface;
use windows::core::PCWSTR;
use windows::Foundation::TypedEventHandler;
use windows::Graphics::Capture::{
    Direct3D11CaptureFrame, Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession,
};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Foundation::{E_INVALIDARG, HWND, INVALID_HANDLE_VALUE, POINT};
use windows::Win32::Graphics::Direct3D::D3D_DRIVER_TYPE_HARDWARE;
use windows::Win32::Graphics::Direct3D11::{
    D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext, ID3D11Texture2D, D3D11_CPU_ACCESS_READ,
    D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAPPED_SUBRESOURCE, D3D11_MAP_READ, D3D11_SDK_VERSION,
    D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING,
};
use windows::Win32::Graphics::Dxgi::{
    IDXGIDevice, IDXGIOutput1, IDXGIOutputDuplication, IDXGIResource, DXGI_ERROR_ACCESS_LOST,
    DXGI_ERROR_WAIT_TIMEOUT, DXGI_OUTDUPL_FRAME_INFO,
};
use windows::Win32::Graphics::Gdi::{MonitorFromPoint, MONITOR_DEFAULTTOPRIMARY};
use windows::Win32::System::Memory::{
    CreateFileMappingW, MapViewOfFile, FILE_MAP_ALL_ACCESS, PAGE_READWRITE,
};
use windows::Win32::System::Threading::GetCurrentProcessId;
use windows::Win32::System::WinRT::Direct3D11::{
    CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess,
};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::System::WinRT::{RoInitialize, RO_INIT_MULTITHREADED};

// ---- shared-memory layout constants ----
const SHM_MAGIC: u32 = 0x5747_4D46; // 'WGMF'
const SHM_VERSION: u32 = 1;
const SLOT_COUNT: u32 = 2;
const SLOT_BYTES: usize = 3840 * 2160 * 4; // 33177600 (4K BGRA8), fits any current frame
const HEADER_BYTES: usize = 64;
const SECTION_BYTES: usize = HEADER_BYTES + (SLOT_COUNT as usize) * SLOT_BYTES;

// header u32 indices (offset / 4)
const I_MAGIC: usize = 0; // [0]
const I_VERSION: usize = 1; // [4]
const I_SLOT_COUNT: usize = 2; // [8]
const I_SLOT_BYTES: usize = 3; // [12]
const I_ACTIVE_SLOT: usize = 4; // [16]
const I_SEQ: usize = 5; // [20]
const I_WIDTH: usize = 6; // [24]
const I_HEIGHT: usize = 7; // [28]
const I_STRIDE: usize = 8; // [32]
const I_FORMAT: usize = 9; // [36]

const PIXEL_FORMAT: DirectXPixelFormat = DirectXPixelFormat::B8G8R8A8UIntNormalized;

fn elog(msg: &str) {
    let _ = writeln!(std::io::stderr(), "[winact-native] {msg}");
}

// ---- shared memory (sole writer) ----
struct Shm {
    base: *mut u8,
}

impl Shm {
    fn create(name: &str) -> windows::core::Result<Shm> {
        // wide, null-terminated name
        let wide: Vec<u16> = name.encode_utf16().chain(std::iter::once(0)).collect();
        let size = SECTION_BYTES as u64;
        unsafe {
            let mapping = CreateFileMappingW(
                INVALID_HANDLE_VALUE,
                None,
                PAGE_READWRITE,
                (size >> 32) as u32,
                (size & 0xFFFF_FFFF) as u32,
                PCWSTR(wide.as_ptr()),
            )?;
            let view = MapViewOfFile(mapping, FILE_MAP_ALL_ACCESS, 0, 0, SECTION_BYTES);
            if view.Value.is_null() {
                return Err(windows::core::Error::from_win32());
            }
            let base = view.Value as *mut u8;
            // zero the header, then write static fields
            std::ptr::write_bytes(base, 0, HEADER_BYTES);
            let shm = Shm { base };
            shm.put(I_MAGIC, SHM_MAGIC);
            shm.put(I_VERSION, SHM_VERSION);
            shm.put(I_SLOT_COUNT, SLOT_COUNT);
            shm.put(I_SLOT_BYTES, SLOT_BYTES as u32);
            shm.put(I_ACTIVE_SLOT, 0);
            shm.put(I_SEQ, 0);
            Ok(shm)
        }
    }

    #[inline]
    fn put(&self, idx: usize, v: u32) {
        unsafe {
            std::ptr::write_volatile((self.base as *mut u32).add(idx), v);
        }
    }

    #[inline]
    fn get(&self, idx: usize) -> u32 {
        unsafe { std::ptr::read_volatile((self.base as *const u32).add(idx)) }
    }

    #[inline]
    fn slot_ptr(&self, slot: u32) -> *mut u8 {
        unsafe { self.base.add(HEADER_BYTES + (slot as usize) * SLOT_BYTES) }
    }

    /// Publish a freshly captured frame: write to the inactive slot, then
    /// metadata, then (release order, last) flip active_slot and bump seq.
    fn publish(&self, width: u32, height: u32, stride: u32, format: u32, pixels: &[u8]) -> u32 {
        let active = self.get(I_ACTIVE_SLOT);
        let inactive = 1 - active;
        debug_assert!(pixels.len() <= SLOT_BYTES);
        unsafe {
            std::ptr::copy_nonoverlapping(pixels.as_ptr(), self.slot_ptr(inactive), pixels.len());
        }
        self.put(I_WIDTH, width);
        self.put(I_HEIGHT, height);
        self.put(I_STRIDE, stride);
        self.put(I_FORMAT, format);
        // ensure pixel + metadata writes are visible before the flip
        fence(Ordering::Release);
        let seq = self.get(I_SEQ) + 1;
        self.put(I_ACTIVE_SLOT, inactive);
        self.put(I_SEQ, seq);
        seq
    }
}

// Sole-writer, single-threaded use. Raw pointer is into a process-lifetime mapping.
unsafe impl Send for Shm {}

struct CaptureMeta {
    seq: u32,
    slot: u32,
    width: u32,
    height: u32,
    stride: u32,
    format: u32,
    black_score: f64,
}

/// Shared path: copy an arbitrary BGRA `ID3D11Texture2D` into a staging texture,
/// map it, pack tightly, compute black_score, and publish to the shm slot.
/// Used by both the WGC and DXGI capture backends.
fn publish_texture(
    device: &ID3D11Device,
    context: &ID3D11DeviceContext,
    tex: &ID3D11Texture2D,
    shm: &Shm,
) -> Result<CaptureMeta, String> {
    unsafe {
        let mut desc = D3D11_TEXTURE2D_DESC::default();
        tex.GetDesc(&mut desc);

        let mut sdesc = desc;
        sdesc.Usage = D3D11_USAGE_STAGING;
        sdesc.BindFlags = 0;
        sdesc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
        sdesc.MiscFlags = 0;
        let mut staging: Option<ID3D11Texture2D> = None;
        device
            .CreateTexture2D(&sdesc, None, Some(&mut staging))
            .map_err(|e| e.to_string())?;
        let staging = staging.ok_or_else(|| "staging texture not created".to_string())?;
        context.CopyResource(&staging, tex);

        let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
        context
            .Map(&staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
            .map_err(|e| e.to_string())?;

        let w = desc.Width as usize;
        let h = desc.Height as usize;
        let src_stride = mapped.RowPitch as usize;
        let dst_stride = w * 4;

        if dst_stride * h > SLOT_BYTES {
            context.Unmap(&staging, 0);
            return Err(format!(
                "frame {}x{} exceeds slot capacity {} bytes",
                w, h, SLOT_BYTES
            ));
        }

        let src = std::slice::from_raw_parts(mapped.pData as *const u8, src_stride * h);
        // tightly-packed BGRA destination buffer
        let mut packed = vec![0u8; dst_stride * h];
        for y in 0..h {
            let s = &src[y * src_stride..y * src_stride + dst_stride];
            packed[y * dst_stride..(y + 1) * dst_stride].copy_from_slice(s);
        }

        // black_score from the packed buffer (same luma sampling as the spike)
        let (mut black, mut n) = (0u64, 0u64);
        let mut y = 0;
        while y < h {
            let row = &packed[y * dst_stride..];
            let mut x = 0;
            while x < w {
                let p = x * 4;
                let (b, gg, r) = (row[p] as u64, row[p + 1] as u64, row[p + 2] as u64);
                let luma = (r * 54 + gg * 183 + b * 19) >> 8;
                if luma < 8 {
                    black += 1;
                }
                n += 1;
                x += 16;
            }
            y += 16;
        }
        context.Unmap(&staging, 0);

        let black_score = if n > 0 { black as f64 / n as f64 } else { 1.0 };
        let format = 0u32; // BGRA8
        let seq = shm.publish(w as u32, h as u32, dst_stride as u32, format, &packed);
        let slot = shm.get(I_ACTIVE_SLOT);

        Ok(CaptureMeta {
            seq,
            slot,
            width: w as u32,
            height: h as u32,
            stride: dst_stride as u32,
            format,
            black_score,
        })
    }
}

fn ensure_ro_init() {
    static ONCE: Once = Once::new();
    ONCE.call_once(|| unsafe {
        let _ = RoInitialize(RO_INIT_MULTITHREADED);
    });
}

/// Create a hardware D3D11 device with BGRA support (shared by both backends).
fn create_d3d_device() -> windows::core::Result<(ID3D11Device, ID3D11DeviceContext)> {
    unsafe {
        let mut device: Option<ID3D11Device> = None;
        let mut context: Option<ID3D11DeviceContext> = None;
        D3D11CreateDevice(
            None,
            D3D_DRIVER_TYPE_HARDWARE,
            None,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None,
            D3D11_SDK_VERSION,
            Some(&mut device),
            None,
            Some(&mut context),
        )?;
        Ok((device.unwrap(), context.unwrap()))
    }
}

// ---- WGC capture ----
#[derive(PartialEq, Eq, Clone, Copy)]
enum TargetKey {
    Monitor,
    Window(isize),
}

type FrameSlot = Arc<(Mutex<Option<Direct3D11CaptureFrame>>, Condvar)>;

struct Capturer {
    key: TargetKey,
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    d3d_winrt: IDirect3DDevice,
    item: GraphicsCaptureItem,
    pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    latest: FrameSlot,
    last_size: Cell<(i32, i32)>,
}

impl Drop for Capturer {
    fn drop(&mut self) {
        let _ = self.session.Close();
        let _ = self.pool.Close();
    }
}

fn window_item_error(error: windows::core::Error) -> String {
    if error.code() == E_INVALIDARG {
        // WGC excludes some otherwise visible HWNDs, e.g. tool windows.
        // Never restyle or activate the HWND, or substitute another surface.
        "wgc_window_item_unavailable".to_owned()
    } else {
        error.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::window_item_error;
    use windows::core::Error;
    use windows::Win32::Foundation::{E_ACCESSDENIED, E_INVALIDARG};

    #[test]
    fn only_create_for_window_invalid_arg_identifies_an_unavailable_item() {
        assert_eq!(
            window_item_error(Error::from_hresult(E_INVALIDARG)),
            "wgc_window_item_unavailable"
        );
        assert_ne!(
            window_item_error(Error::from_hresult(E_ACCESSDENIED)),
            "wgc_window_item_unavailable"
        );
    }
}

impl Capturer {
    fn new(key: TargetKey) -> Result<Capturer, String> {
        ensure_ro_init();
        unsafe {
            let (device, context) = create_d3d_device().map_err(|e| e.to_string())?;

            let dxgi: IDXGIDevice = device.cast().map_err(|e| e.to_string())?;
            let d3d_winrt =
                CreateDirect3D11DeviceFromDXGIDevice(&dxgi).map_err(|e| e.to_string())?;
            let d3d_winrt: IDirect3DDevice = d3d_winrt.cast().map_err(|e| e.to_string())?;

            let interop: IGraphicsCaptureItemInterop =
                windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>()
                    .map_err(|e| e.to_string())?;
            let item: GraphicsCaptureItem = match key {
                TargetKey::Monitor => {
                    let hmon = MonitorFromPoint(POINT { x: 0, y: 0 }, MONITOR_DEFAULTTOPRIMARY);
                    interop.CreateForMonitor(hmon).map_err(|e| e.to_string())?
                }
                TargetKey::Window(h) => interop
                    .CreateForWindow(HWND(h as *mut _))
                    .map_err(window_item_error)?,
            };
            let size: SizeInt32 = item.Size().map_err(|e| e.to_string())?;
            // Harden: a minimized / zero-size window yields a 0x0 item. Creating a
            // frame pool with that size fails/panics, so reject it cleanly here.
            check_capture_item_size(key, size)?;
            elog(&format!("capturer item {}x{}", size.Width, size.Height));

            let pool =
                Direct3D11CaptureFramePool::CreateFreeThreaded(&d3d_winrt, PIXEL_FORMAT, 2, size)
                    .map_err(|e| e.to_string())?;
            let session = pool
                .CreateCaptureSession(&item)
                .map_err(|e| e.to_string())?;
            if matches!(key, TargetKey::Window(_)) {
                session
                    .SetIsCursorCaptureEnabled(false)
                    .map_err(|e| e.to_string())?;
            }

            let latest: FrameSlot = Arc::new((Mutex::new(None), Condvar::new()));
            let latest_cb = latest.clone();
            let pool_cb = pool.clone();
            pool.FrameArrived(&TypedEventHandler::new(
                move |_p: &Option<Direct3D11CaptureFramePool>, _| {
                    if let Ok(frame) = pool_cb.TryGetNextFrame() {
                        let (m, cv) = &*latest_cb;
                        if let Ok(mut g) = m.lock() {
                            *g = Some(frame); // drop any prior unprocessed frame, keep newest
                            cv.notify_all();
                        }
                    }
                    Ok(())
                },
            ))
            .map_err(|e| e.to_string())?;
            session.StartCapture().map_err(|e| e.to_string())?;

            Ok(Capturer {
                key,
                device,
                context,
                d3d_winrt,
                item,
                pool,
                session,
                latest,
                last_size: Cell::new((size.Width, size.Height)),
            })
        }
    }

    /// Take the freshest delivered frame, blocking up to ~2s for the first one.
    fn take_frame(&self) -> Result<Direct3D11CaptureFrame, String> {
        let (m, cv) = &*self.latest;
        let mut g = m.lock().map_err(|_| "frame mutex poisoned".to_string())?;
        if g.is_none() {
            let r = cv
                .wait_timeout(g, std::time::Duration::from_secs(2))
                .map_err(|_| "frame mutex poisoned".to_string())?;
            g = r.0;
        }
        g.take()
            .ok_or_else(|| "no frame within timeout".to_string())
    }
}

fn check_capture_item_size(key: TargetKey, size: SizeInt32) -> Result<(), String> {
    if size.Width <= 0 || size.Height <= 0 {
        return Err(format!(
            "capture target has zero size ({}x{}); window minimized or not capturable",
            size.Width, size.Height
        ));
    }
    if matches!(key, TargetKey::Window(_))
        && (i64::from(size.Width) * i64::from(size.Height) > (SLOT_BYTES / 4) as i64
            || size.Width > 16_384
            || size.Height > 16_384)
    {
        return Err("window capture size exceeds frame limits".to_string());
    }
    Ok(())
}

fn do_capture(cap: &Capturer, shm: &Shm) -> Result<CaptureMeta, String> {
    // Harden: re-check the live item size every call. A minimized window collapses
    // to 0x0 (clean error), and a resized window needs the frame pool recreated so
    // the next frame matches the new dimensions.
    let size = cap.item.Size().map_err(|e| e.to_string())?;
    check_capture_item_size(cap.key, size)?;
    if (size.Width, size.Height) != cap.last_size.get() {
        cap.pool
            .Recreate(&cap.d3d_winrt, PIXEL_FORMAT, 2, size)
            .map_err(|e| format!("frame pool recreate failed: {e}"))?;
        cap.last_size.set((size.Width, size.Height));
        // discard any frame captured at the stale size
        if let Ok(mut g) = cap.latest.0.lock() {
            *g = None;
        }
    }

    let frame = cap.take_frame()?;
    if matches!(cap.key, TargetKey::Window(_)) {
        // The texture dimensions alone reflect the pool size, not necessarily
        // the content when the HWND briefly resized during capture.
        let content = frame.ContentSize().map_err(|e| e.to_string())?;
        if content.Width != size.Width || content.Height != size.Height {
            return Err("window capture content size changed".to_string());
        }
    }
    let surface = frame.Surface().map_err(|e| e.to_string())?;
    let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(|e| e.to_string())?;
    let tex: ID3D11Texture2D = unsafe { access.GetInterface().map_err(|e| e.to_string())? };
    publish_texture(&cap.device, &cap.context, &tex, shm)
}

// ---- DXGI Desktop Duplication capture (monitor-only) ----
struct DxgiCapturer {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    output: IDXGIOutput1,
    dup: IDXGIOutputDuplication,
}

impl DxgiCapturer {
    fn new() -> Result<DxgiCapturer, String> {
        unsafe {
            let (device, context) = create_d3d_device().map_err(|e| e.to_string())?;
            let dxgi: IDXGIDevice = device.cast().map_err(|e| e.to_string())?;
            let adapter = dxgi.GetAdapter().map_err(|e| e.to_string())?;
            // Primary output is index 0.
            let output0 = adapter
                .EnumOutputs(0)
                .map_err(|e| format!("EnumOutputs(0): {e}"))?;
            let output: IDXGIOutput1 = output0.cast().map_err(|e| e.to_string())?;
            let dup = output
                .DuplicateOutput(&device)
                .map_err(|e| format!("DuplicateOutput: {e}"))?;
            Ok(DxgiCapturer {
                device,
                context,
                output,
                dup,
            })
        }
    }

    fn recreate_dup(&mut self) -> Result<(), String> {
        unsafe {
            self.dup = self
                .output
                .DuplicateOutput(&self.device)
                .map_err(|e| format!("re-DuplicateOutput: {e}"))?;
        }
        Ok(())
    }

    fn capture(&mut self, shm: &Shm) -> Result<CaptureMeta, String> {
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            let mut info = DXGI_OUTDUPL_FRAME_INFO::default();
            let mut resource: Option<IDXGIResource> = None;
            let acq = unsafe { self.dup.AcquireNextFrame(500, &mut info, &mut resource) };
            match acq {
                Ok(()) => {
                    let result = (|| -> Result<CaptureMeta, String> {
                        let resource =
                            resource.ok_or_else(|| "dxgi: no desktop resource".to_string())?;
                        let tex: ID3D11Texture2D = resource.cast().map_err(|e| e.to_string())?;
                        publish_texture(&self.device, &self.context, &tex, shm)
                    })();
                    unsafe {
                        let _ = self.dup.ReleaseFrame();
                    }
                    return result;
                }
                Err(e) => {
                    let code = e.code();
                    if code == DXGI_ERROR_WAIT_TIMEOUT {
                        // No new desktop frame yet (static screen). Retry briefly.
                        if Instant::now() >= deadline {
                            return Err("dxgi: no frame within timeout".to_string());
                        }
                        continue;
                    } else if code == DXGI_ERROR_ACCESS_LOST {
                        // Duplication invalidated (mode change / secure desktop). Re-create.
                        self.recreate_dup()?;
                        if Instant::now() >= deadline {
                            return Err("dxgi: access lost, retry exhausted".to_string());
                        }
                        continue;
                    } else {
                        return Err(format!("dxgi AcquireNextFrame failed: {e}"));
                    }
                }
            }
        }
    }
}

// ---- backend selection ----
enum Backend {
    Wgc,
    Dxgi,
    Auto,
}

fn parse_backend(req: &Value) -> Result<Backend, String> {
    match req.get("backend") {
        None => Ok(Backend::Auto),
        Some(Value::String(s)) => match s.as_str() {
            "wgc" => Ok(Backend::Wgc),
            "dxgi" => Ok(Backend::Dxgi),
            "auto" => Ok(Backend::Auto),
            other => Err(format!("unknown backend: {other}")),
        },
        Some(other) => Err(format!("backend must be a string: {other}")),
    }
}

/// (re)create the long-lived WGC capturer only if the target changed, then capture.
fn capture_wgc(
    cap: &mut Option<Capturer>,
    key: TargetKey,
    shm: &Shm,
) -> Result<CaptureMeta, String> {
    let need_new = match cap.as_ref() {
        Some(c) => c.key != key,
        None => true,
    };
    if need_new {
        *cap = None;
        *cap = Some(Capturer::new(key)?);
    }
    let r = do_capture(cap.as_ref().unwrap(), shm);
    if r.is_err() {
        // drop so a clean session is rebuilt on the next attempt
        *cap = None;
    }
    r
}

/// Lazily create the long-lived DXGI duplication, then capture (monitor-only).
fn capture_dxgi(dxgi: &mut Option<DxgiCapturer>, shm: &Shm) -> Result<CaptureMeta, String> {
    if dxgi.is_none() {
        *dxgi = Some(DxgiCapturer::new().map_err(|e| format!("dxgi init: {e}"))?);
    }
    let r = dxgi.as_mut().unwrap().capture(shm);
    if r.is_err() {
        *dxgi = None;
    }
    r
}

fn parse_target(req: &Value) -> Result<TargetKey, String> {
    match req.get("target") {
        None => Ok(TargetKey::Monitor),
        Some(Value::String(s)) if s == "monitor" => Ok(TargetKey::Monitor),
        Some(Value::Object(o)) => {
            if let Some(h) = o.get("hwnd") {
                let hv = h
                    .as_i64()
                    .ok_or_else(|| "hwnd must be an integer".to_string())?;
                Ok(TargetKey::Window(hv as isize))
            } else {
                Err("unknown target object".to_string())
            }
        }
        Some(other) => Err(format!("unsupported target: {other}")),
    }
}

fn capture_response(id: &Value, m: &CaptureMeta, backend: &str) -> Value {
    json!({
        "id": id,
        "status": "ok",
        "seq": m.seq,
        "slot": m.slot,
        "width": m.width,
        "height": m.height,
        "stride": m.stride,
        "format": m.format,
        "black_score": m.black_score,
        "capture_backend": backend
    })
}

fn diag_entry(backend: &str, r: &Result<CaptureMeta, String>, ms: f64) -> Value {
    match r {
        Ok(m) => json!({
            "backend": backend,
            "ok": true,
            "ms": ms,
            "black_score": m.black_score,
            "error": Value::Null
        }),
        Err(e) => json!({
            "backend": backend,
            "ok": false,
            "ms": ms,
            "black_score": Value::Null,
            "error": e
        }),
    }
}

pub(crate) fn run() {
    let pid = unsafe { GetCurrentProcessId() };
    let shm_name = format!("Local\\winact_frame_{pid}");

    let shm = match Shm::create(&shm_name) {
        Ok(s) => s,
        Err(e) => {
            elog(&format!("FATAL: shm create failed: {e}"));
            std::process::exit(1);
        }
    };
    elog(&format!(
        "started pid={pid} shm={shm_name} section_bytes={SECTION_BYTES}"
    ));

    let mut cap: Option<Capturer> = None;
    let mut dxgi: Option<DxgiCapturer> = None;

    let stdin = std::io::stdin();
    let mut reader = stdin.lock();
    let stdout = std::io::stdout();
    let mut writer = stdout.lock();

    loop {
        let msg = match read_message(&mut reader) {
            Ok(Some(m)) => m,
            Ok(None) => {
                elog("stdin EOF, exiting");
                break;
            }
            Err(e) => {
                elog(&format!("stdin read error: {e}, exiting"));
                break;
            }
        };

        let req: Value = match serde_json::from_slice(&msg) {
            Ok(v) => v,
            Err(e) => {
                let resp = json!({"id": Value::Null, "status": "error", "error": format!("bad_json: {e}")});
                let _ = write_message(&mut writer, resp.to_string().as_bytes());
                continue;
            }
        };

        let id = req.get("id").cloned().unwrap_or(Value::Null);
        let cmd = req.get("cmd").and_then(|c| c.as_str()).unwrap_or("");

        let resp: Value = match cmd {
            "ping" => json!({"id": id, "status": "ok", "pong": true}),
            "capabilities" => json!({
                "id": id,
                "status": "ok",
                "version": "winact-native 0.1.0",
                "pid": pid,
                "shm_name": shm_name,
                "slot_count": SLOT_COUNT,
                "slot_bytes": SLOT_BYTES,
                "header_bytes": HEADER_BYTES,
                "backends": ["wgc", "dxgi"]
            }),
            "capture" => match (parse_target(&req), parse_backend(&req)) {
                (Err(e), _) | (_, Err(e)) => {
                    json!({"id": id, "status": "error", "error": e})
                }
                (Ok(key), Ok(backend)) => {
                    let outcome: Result<(CaptureMeta, &str), String> = match key {
                        TargetKey::Window(_) => match backend {
                            Backend::Dxgi => {
                                Err("dxgi backend is monitor-only; hwnd targets require wgc"
                                    .to_string())
                            }
                            _ => capture_wgc(&mut cap, key, &shm).map(|m| (m, "wgc")),
                        },
                        TargetKey::Monitor => match backend {
                            Backend::Wgc => capture_wgc(&mut cap, key, &shm).map(|m| (m, "wgc")),
                            Backend::Dxgi => capture_dxgi(&mut dxgi, &shm).map(|m| (m, "dxgi")),
                            Backend::Auto => match capture_wgc(&mut cap, key, &shm) {
                                Ok(m) => Ok((m, "wgc")),
                                Err(we) => {
                                    elog(&format!("auto: wgc failed ({we}); falling back to dxgi"));
                                    capture_dxgi(&mut dxgi, &shm).map(|m| (m, "dxgi")).map_err(
                                        |de| format!("wgc failed: {we}; dxgi failed: {de}"),
                                    )
                                }
                            },
                        },
                    };
                    match outcome {
                        Ok((m, backend_name)) => capture_response(&id, &m, backend_name),
                        Err(e) => json!({"id": id, "status": "error", "error": e}),
                    }
                }
            },
            "capture_diagnostics" => {
                let t0 = Instant::now();
                let wgc_r = capture_wgc(&mut cap, TargetKey::Monitor, &shm);
                let wgc_ms = t0.elapsed().as_secs_f64() * 1000.0;
                let t1 = Instant::now();
                let dxgi_r = capture_dxgi(&mut dxgi, &shm);
                let dxgi_ms = t1.elapsed().as_secs_f64() * 1000.0;
                json!({
                    "id": id,
                    "status": "ok",
                    "diagnostics": [
                        diag_entry("wgc", &wgc_r, wgc_ms),
                        diag_entry("dxgi", &dxgi_r, dxgi_ms)
                    ]
                })
            }
            "" => json!({"id": id, "status": "error", "error": "missing_cmd"}),
            _ => json!({"id": id, "status": "error", "error": "unknown_cmd"}),
        };

        if let Err(e) = write_message(&mut writer, resp.to_string().as_bytes()) {
            elog(&format!("stdout write error: {e}, exiting"));
            break;
        }
    }

    std::process::exit(0);
}
