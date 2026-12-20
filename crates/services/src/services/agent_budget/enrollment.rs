use std::{fs, io, path::Path};

/// Once enrolled, loss of both service variables must hold ordinary starts too.
/// The marker resides with Vibe's identity-pinned assets, outside worker roots.
pub(super) fn require_configuration(directory: &Path, configured: bool) -> io::Result<()> {
    let marker = directory.join("agent-budget-enrolled-v1");
    match fs::symlink_metadata(&marker) {
        Ok(info) if configured && info.is_file() => Ok(()),
        Ok(_) => Err(io::Error::other(
            "Enrolled project budget configuration unavailable",
        )),
        Err(e) if e.kind() == io::ErrorKind::NotFound && !configured => Ok(()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            match fs::File::create_new(&marker) {
                Ok(file) => file.sync_all()?,
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
                    if !fs::symlink_metadata(&marker)?.is_file() {
                        return Err(e);
                    }
                }
                Err(e) => return Err(e),
            }
            fs::File::open(directory)?.sync_all()
        }
        Err(e) => Err(e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn losing_configuration_after_enrollment_is_a_hold() {
        let dir = tempfile::tempdir().unwrap();
        require_configuration(dir.path(), false).unwrap();
        require_configuration(dir.path(), true).unwrap();
        assert!(require_configuration(dir.path(), false).is_err());
        require_configuration(dir.path(), true).unwrap();
    }
}
