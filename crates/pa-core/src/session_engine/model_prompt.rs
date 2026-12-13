//! The model-dependent system prompt: the owned inputs of a session's prompt
//! and the rebuild that follows a live model switch.
//!
//! The prompt keys on the running model: the per-model layer selects on the
//! `provider/id` selector, and the image-input line states whether that model
//! accepts images. Both must follow a switch, or the model keeps acting on the
//! previous model's capabilities.

/// Everything a builder session's prompt needs besides the model, owned so the
/// prompt can be rebuilt for another model without re-resolving resources.
pub(super) struct ModelPromptInputs {
    pub(super) custom_prompt: Option<String>,
    pub(super) cwd: String,
    pub(super) messages_path: Option<String>,
    pub(super) context_files: Vec<(String, String)>,
    pub(super) skills: Vec<crate::skills::Skill>,
    pub(super) selected_tools: Vec<String>,
    pub(super) allow_recursion: Option<bool>,
    pub(super) rlm_depth: Option<u32>,
    pub(super) generic_mcp_servers: Vec<String>,
    pub(super) prompt_guidelines: Vec<String>,
}

impl ModelPromptInputs {
    /// The assembled prompt for `model`.
    pub(super) fn build(&self, model: &super::turn_boundary::ModelInfo) -> String {
        let selector = format!("{}/{}", model.provider, model.id);
        crate::prompts::system_prompt::build_system_prompt(
            &crate::prompts::system_prompt::BuildSystemPromptOptions {
                custom_prompt: self.custom_prompt.clone(),
                model: Some(selector.as_str()),
                vision_capable: Some(model.input.contains(&pa_types::ai::ModelInput::Image)),
                cwd: self.cwd.clone(),
                messages_path: self.messages_path.clone(),
                context_files: self.context_files.clone(),
                skills: self.skills.clone(),
                selected_tools: Some(self.selected_tools.iter().map(String::as_str).collect()),
                allow_recursion: self.allow_recursion,
                // The session's recursion depth rides the dynamic tail's
                // session-role section: a spawned child's prompt must read
                // "depth: N (not root)" with the child-agent reply doctrine,
                // never the root identity.
                rlm_depth: self.rlm_depth,
                generic_mcp_servers: self.generic_mcp_servers.clone(),
                prompt_guidelines: Some(self.prompt_guidelines.clone()),
                // Set by the Prime Env Harness application at startup
                // and inherited by its daemon and workers.
                environment_harness: std::env::var_os("PRIME_ENV_HARNESS_APP").is_some(),
                ..Default::default()
            },
        )
    }
}
