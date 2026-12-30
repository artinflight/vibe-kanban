use std::{
    collections::HashMap,
    sync::{Arc, OnceLock},
};

use api_types::LoginStatus;
use async_trait::async_trait;
use client_info::ClientInfo;
use db::DBService;
use deployment::{Deployment, DeploymentError, RelayHostsNotConfigured, RemoteClientNotConfigured};
use executors::profile::ExecutorConfigs;
use git::GitService;
use preview_proxy::PreviewProxyService;
use relay_control::{RelayControl, signing::RelaySigningService};
use relay_hosts::RelayHosts;
use relay_webrtc::WebRtcHost;
use remote_info::RemoteInfo;
use services::services::{
    analytics::{AnalyticsConfig, AnalyticsContext, AnalyticsService, generate_user_id},
    approvals::Approvals,
    auth::AuthContext,
    config::{Config, load_config_from_file, save_config_to_file},
    container::ContainerService,
    events::EventService,
    file::FileService,
    file_search::FileSearchCache,
    filesystem::FilesystemService,
    oauth_credentials::OAuthCredentials,
    pr_monitor::PrMonitorService,
    queued_message::QueuedMessageService,
    remote_client::{RemoteClient, RemoteClientError},
    repo::RepoService,
};
use tokio::sync::{Notify, RwLock};
use tokio_util::sync::CancellationToken;
use trusted_key_auth::runtime::TrustedKeyAuthRuntime;
use utils::{
    assets::{config_path, credentials_path, server_signing_key_path, trusted_keys_path},
    msg_store::MsgStore,
};
use uuid::Uuid;
use workspace_manager::WorkspaceManager;
use worktree_manager::WorktreeManager;

use crate::{container::LocalContainerService, pty::PtyService};
mod command;
pub mod container;
mod copy;
pub mod pty;
mod run_context;
mod turn_preservation;

/// Validate operator-pinned identity before any migration, config write or writable DB open.
/// This also protects callers that construct a deployment without the server CLI.
pub async fn validate_startup_identity() -> Result<(), std::io::Error> {
    let assets = utils::assets::asset_dir_path();
    let config_path = assets.join("config.json");
    let workspace_root = match std::fs::read(&config_path) {
        Ok(bytes) => {
            let config: serde_json::Value = serde_json::from_slice(&bytes)
                .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
            let raw = String::from_utf8(bytes)
                .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
            let effective = Config::from(raw);
            let requested = config.get("workspace_dir").and_then(|p| p.as_str());
            if requested != effective.workspace_dir.as_deref() {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    "configuration migration changed workspace identity",
                ));
            }
            match config.get("workspace_dir") {
                None | Some(serde_json::Value::Null) => {
                    WorktreeManager::get_default_worktree_base_dir()
                }
                Some(serde_json::Value::String(path)) if !path.trim().is_empty() => {
                    utils::path::expand_tilde(path)
                }
                _ => {
                    return Err(std::io::Error::new(
                        std::io::ErrorKind::InvalidData,
                        "invalid workspace_dir",
                    ));
                }
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            WorktreeManager::get_default_worktree_base_dir()
        }
        Err(e) => return Err(e),
    };
    let pin = std::env::var_os("VK_RUNTIME_IDENTITY_FILE")
        .filter(|p| !p.is_empty())
        .ok_or_else(|| {
            std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "VK_RUNTIME_IDENTITY_FILE is required; runtime identity is not established",
            )
        })?;
    let identity = utils::runtime_safety::validate_runtime_identity(
        std::path::Path::new(&pin),
        &assets.join("db.v2.sqlite"),
        &workspace_root,
    )?;
    DBService::verify_dataset_identity(&identity.database, &identity.dataset_id).await
}

const EVENT_HISTORY_BYTES: usize = 1024 * 1024;
const EVENT_CHANNEL_CAPACITY: usize = 1024;

fn is_local_auth_disabled() -> bool {
    let Ok(value) = std::env::var("VK_DISABLE_AUTH") else {
        return false;
    };

    let normalized = value.trim().to_ascii_lowercase();
    matches!(normalized.as_str(), "1" | "true" | "yes" | "on")
}

fn is_pr_monitor_disabled() -> bool {
    let Ok(value) = std::env::var("VK_DISABLE_PR_MONITOR") else {
        return false;
    };

    let normalized = value.trim().to_ascii_lowercase();
    matches!(normalized.as_str(), "1" | "true" | "yes" | "on")
}

// This recovery release cannot enable automatic attachment deletion at runtime.
pub const AUTOMATIC_ATTACHMENT_CLEANUP: bool = false;

fn attachment_cleanup_disabled(value: Option<&str>) -> bool {
    value.is_some_and(|value| {
        matches!(
            value.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        )
    })
}

#[derive(Clone)]
pub struct LocalDeployment {
    config: Arc<RwLock<Config>>,
    user_id: String,
    db: DBService,
    workspace_manager: WorkspaceManager,
    analytics: Option<AnalyticsService>,
    container: LocalContainerService,
    git: GitService,
    repo: RepoService,
    file: FileService,
    filesystem: FilesystemService,
    events: EventService,
    file_search_cache: Arc<FileSearchCache>,
    approvals: Approvals,
    queued_message_service: QueuedMessageService,
    remote_client: Result<RemoteClient, RemoteClientNotConfigured>,
    auth_context: AuthContext,
    oauth_handoffs: Arc<RwLock<HashMap<Uuid, PendingHandoff>>>,
    trusted_key_auth: TrustedKeyAuthRuntime,
    relay_signing: RelaySigningService,
    relay_control: Arc<RelayControl>,
    client_info: ClientInfo,
    remote_info: RemoteInfo,
    preview_proxy: PreviewProxyService,
    relay_hosts: Option<Arc<RelayHosts>>,
    shutdown: CancellationToken,
    webrtc_host: OnceLock<Arc<WebRtcHost>>,
    ssh_config: Arc<russh::server::Config>,
    pty: PtyService,
    pr_sync_notify: Arc<Notify>,
    background_started: Arc<OnceLock<()>>,
}

#[derive(Debug, Clone)]
struct PendingHandoff {
    provider: String,
    app_verifier: String,
}

#[async_trait]
impl Deployment for LocalDeployment {
    async fn new(shutdown: CancellationToken) -> Result<Self, DeploymentError> {
        validate_startup_identity().await?;
        let fixed_holds = services::services::fixed_baseline::startup_holds()
            .map_err(|e| DeploymentError::Other(anyhow::anyhow!(e)))?;
        // Run one-time process logs migration from DB to filesystem
        services::services::execution_process::migrate_execution_logs_to_files()
            .await
            .map_err(|e| DeploymentError::Other(anyhow::anyhow!("Migration failed: {}", e)))?;

        let mut raw_config = load_config_from_file(&config_path()).await;

        let profiles = ExecutorConfigs::get_cached();
        if !raw_config.onboarding_acknowledged
            && let Ok(recommended_executor) = profiles.get_recommended_executor_profile().await
        {
            raw_config.executor_profile = recommended_executor;
        }

        // Check if app version has changed and set release notes flag
        {
            let current_version = utils::version::APP_VERSION;
            let stored_version = raw_config.last_app_version.as_deref();

            if stored_version != Some(current_version) {
                // Show release notes only if this is an upgrade (not first install)
                raw_config.show_release_notes = stored_version.is_some();
                raw_config.last_app_version = Some(current_version.to_string());
            }
        }

        // Always save config (may have been migrated or version updated)
        save_config_to_file(&raw_config, &config_path()).await?;

        if let Some(workspace_dir) = &raw_config.workspace_dir {
            let path = utils::path::expand_tilde(workspace_dir);
            WorktreeManager::set_workspace_dir_override(path);
        }

        let config = Arc::new(RwLock::new(raw_config));
        let user_id = generate_user_id();
        let analytics = AnalyticsConfig::new().map(AnalyticsService::new);
        let git = GitService::new();
        let repo = RepoService::new();
        let msg_stores = Arc::new(RwLock::new(HashMap::new()));
        let filesystem = FilesystemService::new();

        // Create shared components for EventService
        let events_msg_store = Arc::new(MsgStore::with_limits(
            EVENT_HISTORY_BYTES,
            EVENT_CHANNEL_CAPACITY,
        ));
        let events_entry_count = Arc::new(RwLock::new(0));

        // Create DB with event hooks
        let db = {
            let hook = EventService::create_hook(
                events_msg_store.clone(),
                events_entry_count.clone(),
                DBService::new().await?, // Temporary DB service for the hook
            );
            DBService::new_with_after_connect(hook).await?
        };

        services::services::fixed_baseline::verify_startup_holds(&db.pool, &fixed_holds)
            .await
            .map_err(|e| DeploymentError::Other(anyhow::anyhow!(e)))?;
        let file = FileService::new(db.clone().pool)?;
        if !AUTOMATIC_ATTACHMENT_CLEANUP
            || attachment_cleanup_disabled(
                std::env::var("DISABLE_ATTACHMENT_CLEANUP").ok().as_deref(),
            )
        {
            tracing::info!("Automatic attachment cleanup disabled pending human QA");
        } else {
            let file_service = file.clone();
            tokio::spawn(async move {
                tracing::info!("Starting orphaned file cleanup...");
                if let Err(e) = file_service.delete_orphaned_files().await {
                    tracing::error!("Failed to clean up orphaned files: {}", e);
                }
            });
        }

        let approvals = Approvals::new();
        let queued_message_service = QueuedMessageService::new();
        queued_message_service.restore(&db.pool).await?;

        let oauth_credentials = Arc::new(OAuthCredentials::new(credentials_path()));
        if let Err(e) = oauth_credentials.load().await {
            tracing::warn!(?e, "failed to load OAuth credentials");
        }

        let profile_cache = Arc::new(RwLock::new(None));
        let auth_context = AuthContext::new(oauth_credentials.clone(), profile_cache.clone());

        let api_base = std::env::var("VK_SHARED_API_BASE")
            .ok()
            .or_else(|| option_env!("VK_SHARED_API_BASE").map(|s| s.to_string()));
        let relay_api_base = std::env::var("VK_SHARED_RELAY_API_BASE")
            .ok()
            .or_else(|| option_env!("VK_SHARED_RELAY_API_BASE").map(|s| s.to_string()));
        let remote_info = RemoteInfo::new();
        if let Some(api_base) = api_base.clone() {
            remote_info
                .set_api_base(api_base)
                .expect("api_base already set");
        }
        if let Some(relay_api_base) = relay_api_base {
            remote_info
                .set_relay_api_base(relay_api_base)
                .expect("relay_api_base already set");
        }

        let remote_client = match remote_info.get_api_base() {
            Some(url) => match RemoteClient::new(&url, auth_context.clone()) {
                Ok(client) => {
                    tracing::info!("Remote client initialized with URL: {}", url);
                    Ok(client)
                }
                Err(e) => {
                    tracing::error!(?e, "failed to create remote client");
                    Err(RemoteClientNotConfigured)
                }
            },
            None => {
                tracing::info!("VK_SHARED_API_BASE not set; remote features disabled");
                Err(RemoteClientNotConfigured)
            }
        };

        let oauth_handoffs = Arc::new(RwLock::new(HashMap::new()));
        let trusted_key_auth = TrustedKeyAuthRuntime::new(trusted_keys_path());
        let relay_signing = RelaySigningService::load_or_generate(&server_signing_key_path())
            .expect("Failed to load or generate server signing key");
        let relay_control = Arc::new(RelayControl::new());
        let client_info = ClientInfo::new();
        let preview_proxy = PreviewProxyService::new();

        let ssh_config = embedded_ssh::config::build_config(relay_signing.signing_key());

        // We need to make analytics accessible to the ContainerService
        // TODO: Handle this more gracefully
        let analytics_ctx = analytics.as_ref().map(|s| AnalyticsContext {
            user_id: user_id.clone(),
            analytics_service: s.clone(),
        });
        let workspace_manager = WorkspaceManager::new(db.clone());
        let container = LocalContainerService::new(
            db.clone(),
            msg_stores.clone(),
            config.clone(),
            git.clone(),
            file.clone(),
            analytics_ctx,
            approvals.clone(),
            queued_message_service.clone(),
            remote_client.clone().ok(),
        )
        .await;

        let events = EventService::new(db.clone(), events_msg_store, events_entry_count);

        let file_search_cache = Arc::new(FileSearchCache::new());

        let pty = PtyService::new();
        let relay_hosts = match remote_client.clone().ok() {
            Some(remote_client) => Some(Arc::new(
                RelayHosts::load(
                    remote_client,
                    remote_info.clone(),
                    relay_signing.clone(),
                    shutdown.child_token(),
                )
                .await,
            )),
            None => None,
        };
        let pr_sync_notify = Arc::new(Notify::new());

        let deployment = Self {
            config,
            user_id,
            db,
            workspace_manager,
            analytics,
            container,
            git,
            repo,
            file,
            filesystem,
            events,
            file_search_cache,
            approvals,
            queued_message_service,
            remote_client,
            auth_context,
            oauth_handoffs,
            trusted_key_auth,
            relay_signing,
            relay_control,
            client_info,
            remote_info,
            preview_proxy,
            relay_hosts,
            shutdown,
            webrtc_host: OnceLock::new(),
            ssh_config,
            pty,
            pr_sync_notify,
            background_started: Arc::new(OnceLock::new()),
        };

        Ok(deployment)
    }

    async fn start_background_services(&self) -> Result<(), DeploymentError> {
        if self.background_started.set(()).is_err() {
            return Ok(());
        }
        self.container
            .spawn_github_sync_worker(self.shutdown.clone());
        if executors::graphify::ENABLED {
            tokio::spawn(executors::graphify::serve(self.shutdown.clone()));
            let shutdown = self.shutdown.clone();
            let pool = self.db.pool.clone();
            tokio::spawn(async move {
                use executors::graphify::{Checkout, enqueue};
                // Do not compete with startup, or materialize archived worktrees.
                let mut delay = 5;
                loop {
                    tokio::select! {
                        _ = shutdown.cancelled() => break,
                        _ = tokio::time::sleep(std::time::Duration::from_secs(delay)) => {}
                    }
                    delay = 900;
                    if let Ok(repos) = db::models::repo::Repo::list_all(&pool).await {
                        for repo in repos {
                            enqueue(Checkout::base(repo.id, repo.path), false);
                        }
                    }
                    let trees = sqlx::query_as::<_, (Uuid,Uuid,String,String,String)>(
                        "SELECT r.id,w.id,w.container_ref,r.name,r.path FROM workspaces w
                         JOIN workspace_repos wr ON wr.workspace_id=w.id
                         JOIN repos r ON r.id=wr.repo_id
                         WHERE w.container_ref IS NOT NULL AND NOT w.archived AND NOT w.worktree_deleted
                         ORDER BY w.updated_at DESC"
                    ).fetch_all(&pool).await;
                    if let Ok(trees) = trees {
                        for (repo, workspace, root, name, registered) in trees {
                            if let Some(job) = Checkout::workspace(
                                repo,
                                workspace,
                                root.as_ref(),
                                &name,
                                registered.into(),
                            ) {
                                enqueue(job, false);
                            }
                        }
                    }
                }
            });
        }
        if is_pr_monitor_disabled() {
            tracing::info!("PR monitor disabled by VK_DISABLE_PR_MONITOR");
        } else {
            let analytics = self.analytics.as_ref().map(|s| AnalyticsContext {
                user_id: self.user_id.clone(),
                analytics_service: s.clone(),
            });
            PrMonitorService::spawn(
                self.db.clone(),
                analytics,
                self.container.clone(),
                self.remote_client.clone().ok(),
                self.pr_sync_notify.clone(),
            )
            .await;
        }
        Ok(())
    }

    fn user_id(&self) -> &str {
        &self.user_id
    }

    fn config(&self) -> &Arc<RwLock<Config>> {
        &self.config
    }

    fn db(&self) -> &DBService {
        &self.db
    }

    fn analytics(&self) -> &Option<AnalyticsService> {
        &self.analytics
    }

    fn container(&self) -> &impl ContainerService {
        &self.container
    }

    fn git(&self) -> &GitService {
        &self.git
    }

    fn repo(&self) -> &RepoService {
        &self.repo
    }

    fn file(&self) -> &FileService {
        &self.file
    }

    fn filesystem(&self) -> &FilesystemService {
        &self.filesystem
    }

    fn events(&self) -> &EventService {
        &self.events
    }

    fn file_search_cache(&self) -> &Arc<FileSearchCache> {
        &self.file_search_cache
    }

    fn approvals(&self) -> &Approvals {
        &self.approvals
    }

    fn queued_message_service(&self) -> &QueuedMessageService {
        &self.queued_message_service
    }

    fn auth_context(&self) -> &AuthContext {
        &self.auth_context
    }

    fn relay_control(&self) -> &Arc<RelayControl> {
        &self.relay_control
    }

    fn relay_signing(&self) -> &RelaySigningService {
        &self.relay_signing
    }

    fn client_info(&self) -> &ClientInfo {
        &self.client_info
    }

    fn remote_info(&self) -> &RemoteInfo {
        &self.remote_info
    }

    fn preview_proxy(&self) -> &PreviewProxyService {
        &self.preview_proxy
    }

    fn relay_hosts(&self) -> Result<&Arc<RelayHosts>, RelayHostsNotConfigured> {
        self.relay_hosts.as_ref().ok_or(RelayHostsNotConfigured)
    }

    fn trusted_key_auth(&self) -> &TrustedKeyAuthRuntime {
        &self.trusted_key_auth
    }
}

impl LocalDeployment {
    pub fn webrtc_host(&self) -> Option<Arc<WebRtcHost>> {
        let local_addr = self.client_info.get_server_addr()?;

        Some(
            self.webrtc_host
                .get_or_init(|| Arc::new(WebRtcHost::new(local_addr, self.shutdown.child_token())))
                .clone(),
        )
    }

    pub fn workspace_manager(&self) -> &WorkspaceManager {
        &self.workspace_manager
    }

    pub fn remote_client(&self) -> Result<RemoteClient, RemoteClientNotConfigured> {
        self.remote_client.clone()
    }

    pub async fn get_login_status(&self) -> LoginStatus {
        // A local-only install has no remote API to authenticate against; keep local UI gates open.
        if is_local_auth_disabled() || self.remote_info.get_api_base().is_none() {
            self.auth_context.clear_profile().await;
            self.auth_context.clear_remote_auth_degraded_slug().await;
            return LoginStatus::LoggedIn { profile: None };
        }

        if self.auth_context.get_credentials().await.is_none() {
            self.auth_context.clear_profile().await;
            self.auth_context.clear_remote_auth_degraded_slug().await;
            return LoginStatus::LoggedOut;
        };

        if let Some(cached_profile) = self.auth_context.cached_profile().await {
            return LoginStatus::LoggedIn {
                profile: Some(cached_profile),
            };
        }

        let Ok(client) = self.remote_client() else {
            return LoginStatus::LoggedOut;
        };

        match client.profile().await {
            Ok(profile) => {
                self.auth_context.clear_remote_auth_degraded_slug().await;
                self.auth_context.set_profile(profile.clone()).await;
                LoginStatus::LoggedIn {
                    profile: Some(profile),
                }
            }
            Err(RemoteClientError::Auth) => {
                let _ = self.auth_context.clear_credentials().await;
                self.auth_context.clear_profile().await;
                self.auth_context.clear_remote_auth_degraded_slug().await;
                LoginStatus::LoggedOut
            }
            Err(err) => {
                if self.auth_context.get_credentials().await.is_none() {
                    self.auth_context.clear_profile().await;
                    self.auth_context.clear_remote_auth_degraded_slug().await;
                    return LoginStatus::LoggedOut;
                }

                self.auth_context
                    .set_remote_auth_degraded_slug(
                        err.degraded_slug()
                            .unwrap_or_else(RemoteClientError::generic_degraded_slug),
                    )
                    .await;
                LoginStatus::LoggedIn { profile: None }
            }
        }
    }

    pub async fn store_oauth_handoff(
        &self,
        handoff_id: Uuid,
        provider: String,
        app_verifier: String,
    ) {
        self.oauth_handoffs.write().await.insert(
            handoff_id,
            PendingHandoff {
                provider,
                app_verifier,
            },
        );
    }

    pub async fn take_oauth_handoff(&self, handoff_id: &Uuid) -> Option<(String, String)> {
        self.oauth_handoffs
            .write()
            .await
            .remove(handoff_id)
            .map(|state| (state.provider, state.app_verifier))
    }

    pub fn pty(&self) -> &PtyService {
        &self.pty
    }

    pub fn ssh_config(&self) -> &Arc<russh::server::Config> {
        &self.ssh_config
    }

    pub fn trigger_pr_sync(&self) {
        self.pr_sync_notify.notify_one();
    }
}

#[cfg(test)]
mod attachment_cleanup_tests {
    use super::attachment_cleanup_disabled;

    #[test]
    fn explicit_disable_values_preserve_attachments() {
        for value in ["1", "true", "YES", " on "] {
            assert!(attachment_cleanup_disabled(Some(value)));
        }
    }

    #[test]
    fn unset_or_false_values_preserve_existing_default() {
        for value in [
            None,
            Some(""),
            Some("0"),
            Some("false"),
            Some("no"),
            Some("off"),
        ] {
            assert!(!attachment_cleanup_disabled(value));
        }
    }
}
