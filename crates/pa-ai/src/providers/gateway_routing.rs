//! Vercel AI Gateway request options shared by the adapters that talk to the
//! Gateway (`/v1/chat/completions` and `/v1/messages`): provider routing and
//! zero data retention.

use std::sync::OnceLock;

use pa_types::ai::{Model, VercelGatewayRouting};
use serde_json::{json, Map, Value};

type OptOut = Box<dyn Fn(&Model) -> bool + Send + Sync>;

/// The process's record of the models whose user turned zero data retention
/// off. Unset, no model is opted out.
static ZERO_DATA_RETENTION_OPT_OUT: OnceLock<OptOut> = OnceLock::new();

/// Register which models do not ask the Gateway for zero data retention.
/// Every Gateway request asks for it unless `opted_out` answers `true` for
/// its model, so a process that registers nothing always asks. `opted_out`
/// runs on each request, which lets a changed preference apply to the next
/// one. Only the first registration in a process takes effect.
pub fn set_zero_data_retention_opt_out(opted_out: impl Fn(&Model) -> bool + Send + Sync + 'static) {
    // A later registration is ignored by design: one process serves one
    // settings directory.
    let _ = ZERO_DATA_RETENTION_OPT_OUT.set(Box::new(opted_out));
}

/// The top-level `providerOptions` request field for a Gateway model, or
/// `None` when there is nothing to ask for. `zeroDataRetention` is sent
/// unless the model is opted out; `only` is a hard allow-list and stays a
/// separate key from the `order` preference.
pub(crate) fn provider_options(
    model: &Model,
    routing: Option<&VercelGatewayRouting>,
) -> Option<Value> {
    let mut gateway = Map::new();
    if !ZERO_DATA_RETENTION_OPT_OUT
        .get()
        .is_some_and(|opted_out| opted_out(model))
    {
        gateway.insert("zeroDataRetention".into(), json!(true));
    }
    if let Some(only) = routing.and_then(|routing| routing.only.as_ref()) {
        gateway.insert("only".into(), json!(only));
    }
    if let Some(order) = routing.and_then(|routing| routing.order.as_ref()) {
        gateway.insert("order".into(), json!(order));
    }
    (!gateway.is_empty()).then(|| json!({ "gateway": Value::Object(gateway) }))
}
