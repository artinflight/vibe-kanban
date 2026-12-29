//! One optional, backend-authorized slot for the fixed composer sampler.
//! The systemd inventory still includes every Codex unit.

const SAMPLER: &str = "vk-exec-codex-composer.service";

pub(super) fn enabled(systemd: bool, workspaces: usize, setting: Option<&str>) -> bool {
    systemd && workspaces == 8 && setting == Some("1")
}

pub(super) fn workspace_count(inventory: &str, separate: bool) -> usize {
    let mut predictions = 0;
    let mut total = 0;
    for unit in inventory
        .lines()
        .filter_map(|line| line.split_whitespace().next())
    {
        total += 1;
        if unit == SAMPLER {
            predictions += 1;
        }
    }
    // Unknown units, similar names and ambiguous inventories stay counted.
    if separate && predictions == 1 {
        total - 1
    } else {
        total
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requires_explicit_systemd_budget() {
        assert!(enabled(true, 8, Some("1")));
        for setting in [None, Some(""), Some("0"), Some("2")] {
            assert!(!enabled(true, 8, setting));
        }
        assert!(!enabled(false, 8, Some("1")));
        assert!(!enabled(true, 7, Some("1")));
    }

    #[test]
    fn accounts_for_one_sampler_without_expanding_workspace_capacity() {
        for n in 0..=9 {
            let agents = "vk-exec-codex-agent.service loaded active running\n".repeat(n);
            let both = format!("{agents}{SAMPLER} loaded active running\n");
            assert_eq!(workspace_count(&agents, true), n);
            assert_eq!(workspace_count(&both, true), n);
            assert_eq!(workspace_count(&both, false), n + 1);
        }
    }

    #[test]
    fn no_credit_for_lookalikes_or_duplicates() {
        let other = format!("vk-exec-codex-composer-2.service {SAMPLER}\n");
        assert_eq!(workspace_count(&other, true), 1);
        assert_eq!(workspace_count(&format!("{SAMPLER}\n{SAMPLER}"), true), 2);
    }
}
