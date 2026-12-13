//! The saved per-model zero-data-retention choice reaches the request body.
//! One test in its own binary: the preference registers once per process.

use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::mpsc;

use pa_core::settings::SettingsManager;
use pa_types::ai::{Context, Model};
use serde_json::{json, Value};

/// Serve every request with an error, handing each JSON body to the test.
fn capture_server() -> (String, mpsc::Receiver<Value>) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
    let address = listener.local_addr().expect("address");
    let (bodies, received) = mpsc::channel();
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.expect("connection");
            let mut reader = BufReader::new(stream.try_clone().expect("clone"));
            let mut length = 0;
            loop {
                let mut line = String::new();
                reader.read_line(&mut line).expect("header");
                if line == "\r\n" {
                    break;
                }
                if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                    length = value.trim().parse().expect("content length");
                }
            }
            let mut body = vec![0; length];
            reader.read_exact(&mut body).expect("body");
            bodies
                .send(serde_json::from_slice(&body).expect("JSON body"))
                .expect("test is listening");
            stream
                .write_all(
                    b"HTTP/1.1 400 Bad Request\r\ncontent-length: 0\r\nconnection: close\r\n\r\n",
                )
                .expect("response");
        }
    });
    // The path carries the Gateway host, which is how adapters recognize it.
    (format!("http://{address}/ai-gateway.vercel.sh"), received)
}

#[tokio::test]
async fn the_saved_choice_decides_what_each_gateway_request_asks_for() {
    let agent_dir = tempfile::tempdir().expect("agent dir");
    pa_core::models::apply_zero_data_retention_settings(agent_dir.path());
    let (base_url, bodies) = capture_server();
    let model = |api: &str| -> Model {
        serde_json::from_value(json!({
            "id": "vendor/model", "name": "Model", "api": api,
            "provider": "vercel-ai-gateway", "baseUrl": base_url,
            "reasoning": false, "input": ["text"],
            "cost": { "input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0 },
            "contextWindow": 128_000, "maxTokens": 4096,
            "compat": { "vercelGatewayRouting": { "order": ["a"] } },
        }))
        .expect("model")
    };
    let context = Context {
        system_prompt: None,
        messages: Vec::new(),
        tools: None,
    };
    let options = || {
        let mut options = pa_ai::types::SimpleStreamOptions::default();
        options.base.api_key = Some("test-key".to_string());
        Some(options)
    };
    let set = |enabled| {
        SettingsManager::create(agent_dir.path(), agent_dir.path())
            .set_zero_data_retention("vercel-ai-gateway/vendor/model", enabled)
            .expect("save");
    };

    for api in ["openai-completions", "anthropic-messages"] {
        let mut asked = Vec::new();
        // Never toggled, turned off, turned back on.
        for choice in [None, Some(false), Some(true)] {
            if let Some(enabled) = choice {
                set(enabled);
            }
            pa_ai::complete_simple(&model(api), &context, options())
                .await
                .expect("the provider is registered");
            let body = bodies.try_recv().expect("one request");
            asked.push(body["providerOptions"].clone());
        }
        let with = json!({ "gateway": { "zeroDataRetention": true, "order": ["a"] } });
        let without = json!({ "gateway": { "order": ["a"] } });
        assert_eq!(asked, vec![with.clone(), without, with], "{api}");
    }
}
