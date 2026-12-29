//! Optional owner-installed CU policy. Only an authenticated capacity action can
//! carry a renewable grant. A missing response, timeout or invalid DB identity holds work.
use std::{io, path::PathBuf, process::Stdio, time::Duration};

mod enrollment;

use sqlx::SqlitePool;
use uuid::Uuid;

// CU issues daily allocations as account:codex:weekly-reset:day-opening:generation.
// Other modes (including operator weekly runs) have separate identifiers.
fn daily_allocation(allocation: &str) -> bool {
    let Some((account, period)) = allocation.rsplit_once(":codex:") else {
        return false;
    };
    let mut fields = period.split(':');
    !account.is_empty()
        && (0..3).all(|_| {
            fields.next().is_some_and(|v| {
                !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit()) && v.parse::<u64>().is_ok()
            })
        })
        && fields.next().is_none()
}

pub async fn check(
    pool: &SqlitePool,
    session: Uuid,
    mode: &str,
    grant: Option<(Uuid, u64, u64, &str)>,
) -> io::Result<()> {
    let (helper, policy) = match (
        std::env::var_os("VK_AGENT_BUDGET_HELPER"),
        std::env::var_os("VK_AGENT_BUDGET_POLICY"),
    ) {
        (None, None) => {
            return enrollment::require_configuration(&utils::assets::asset_dir_path(), false);
        }
        (Some(h), Some(p)) => (PathBuf::from(h), PathBuf::from(p)),
        _ => return Err(io::Error::other("Agent budget installation incomplete")),
    };
    if !helper.is_absolute() || !policy.is_absolute() {
        return Err(io::Error::other(
            "Agent budget requires absolute service paths",
        ));
    }
    // A child or repo-only workspace must not lose the parent's project budget.
    enrollment::require_configuration(&utils::assets::asset_dir_path(), true)?;
    let identities: Vec<Option<Uuid>> = sqlx::query_scalar(include_str!("agent_budget_scope.sql"))
        .bind(session)
        .fetch_all(pool)
        .await
        .map_err(io::Error::other)?;
    if identities.is_empty() || identities.iter().any(Option::is_none) {
        return Err(io::Error::other(
            "Project budget held: unresolved workspace identity",
        ));
    }
    let mut cmd = tokio::process::Command::new("/usr/bin/python3");
    cmd.kill_on_drop(true)
        .args(["-I", "-B"])
        .arg(helper)
        .arg(policy)
        .arg(
            if grant.is_some_and(|(_, _, _, allocation)| daily_allocation(allocation)) {
                format!("daily-{mode}")
            } else {
                mode.to_owned()
            },
        )
        .arg(session.to_string());
    let (id, seq, expires) = grant
        .map(|(id, s, e, _)| (id.to_string(), s, e))
        .unwrap_or_default();
    cmd.arg(id).arg(seq.to_string()).arg(expires.to_string());
    for project in identities.into_iter().flatten() {
        cmd.arg(project.to_string());
    }
    cmd.current_dir("/")
        .stdin(Stdio::null())
        .stderr(Stdio::null());
    let output = tokio::time::timeout(Duration::from_secs(3), cmd.output())
        .await
        .map_err(|_| io::Error::other("Project budget authority timed out"))??;
    if output.status.success() && output.stdout == b"allow\n" {
        Ok(())
    } else {
        let reason = String::from_utf8_lossy(&output.stdout);
        Err(io::Error::other(format!(
            "Project budget held: {}",
            reason.trim().chars().take(160).collect::<String>()
        )))
    }
}

#[cfg(test)]
mod tests {
    use super::daily_allocation;

    #[test]
    fn recognizes_only_cu_daily_allocations() {
        assert!(daily_allocation(
            "test-account:codex:1800000000000:1799990000000:0"
        ));
        for other in [
            "weekly:abcd",
            "credit:abcd",
            "",
            "acct:codex:1:2",
            "acct:codex:1:x:0",
            "acct:codex:1:2:3:4",
        ] {
            assert!(!daily_allocation(other));
        }
    }
}
