//! Bounded stdio framing shared by the Windows runtime and portable tests.

use std::io::{Error, ErrorKind, Read, Write};

/// Native sidecar messages are compact JSON; 8 MiB bounds reads before allocation.
pub(crate) const MAX_FRAME_BYTES: usize = 8 * 1024 * 1024;

pub(crate) fn read_message<R: Read>(r: &mut R) -> std::io::Result<Option<Vec<u8>>> {
    let mut len_buf = [0u8; 4];
    match r.read_exact(&mut len_buf) {
        Ok(()) => {}
        Err(e) if e.kind() == ErrorKind::UnexpectedEof => return Ok(None),
        Err(e) => return Err(e),
    }
    let n = u32::from_le_bytes(len_buf) as usize;
    if n > MAX_FRAME_BYTES {
        return Err(Error::new(
            ErrorKind::InvalidData,
            "sidecar frame exceeds maximum size",
        ));
    }
    let mut buf = vec![0u8; n];
    r.read_exact(&mut buf)?;
    Ok(Some(buf))
}

pub(crate) fn write_message<W: Write>(w: &mut W, payload: &[u8]) -> std::io::Result<()> {
    if payload.len() > MAX_FRAME_BYTES {
        return Err(Error::new(
            ErrorKind::InvalidInput,
            "sidecar frame exceeds maximum size",
        ));
    }
    w.write_all(&(payload.len() as u32).to_le_bytes())?;
    w.write_all(payload)?;
    w.flush()
}

#[cfg(test)]
mod tests {
    use super::{read_message, write_message, MAX_FRAME_BYTES};
    use std::io::{ErrorKind, Read};

    struct PanicsOnBodyRead {
        prefix: [u8; 4],
        offset: usize,
    }

    impl Read for PanicsOnBodyRead {
        fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
            if self.offset < self.prefix.len() {
                let remaining = self.prefix.len() - self.offset;
                let count = remaining.min(buf.len());
                buf[..count].copy_from_slice(&self.prefix[self.offset..self.offset + count]);
                self.offset += count;
                return Ok(count);
            }
            panic!("oversized frame body was read before rejection");
        }
    }

    #[test]
    fn oversized_inbound_frame_is_rejected_before_body_read() {
        let mut reader = PanicsOnBodyRead {
            prefix: ((MAX_FRAME_BYTES as u32) + 1).to_le_bytes(),
            offset: 0,
        };
        let err = read_message(&mut reader).expect_err("oversized frame must fail");
        assert_eq!(err.kind(), ErrorKind::InvalidData);
    }

    #[test]
    fn outbound_frame_is_bounded() {
        struct Sink;
        impl std::io::Write for Sink {
            fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
                Ok(buf.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        let too_large = vec![0u8; MAX_FRAME_BYTES + 1];
        let err = write_message(&mut Sink, &too_large).expect_err("oversized frame must fail");
        assert_eq!(err.kind(), ErrorKind::InvalidInput);
    }

    #[test]
    fn short_prefix_is_clean_eof() {
        let mut reader = std::io::Cursor::new(Vec::<u8>::new());
        assert!(read_message(&mut reader).unwrap().is_none());
    }
}
