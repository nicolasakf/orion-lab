//! The user's per-model zero-data-retention choices, wired into the provider
//! request layer.

use std::path::PathBuf;

use crate::settings::SettingsManager;

/// Apply the `zeroDataRetentionOffModels` setting of `agent_dir` to every
/// Vercel AI Gateway request this process sends. The setting is read per
/// request, so a change made by any session reaches all of them. Without this
/// call, or when the settings cannot be read, requests ask for zero data
/// retention. Process entry points call it once, before any model request.
pub fn apply_zero_data_retention_settings(agent_dir: impl Into<PathBuf>) {
    let agent_dir = agent_dir.into();
    pa_ai::set_zero_data_retention_opt_out(move |model| {
        // Only the global scope is read, so the working directory the
        // manager is built with does not matter.
        let key = format!("{}/{}", model.provider, model.id);
        SettingsManager::create(&agent_dir, &agent_dir)
            .get_zero_data_retention_off_models()
            .contains(&key)
    });
}
