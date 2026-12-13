//! `notifyOnIdle` for a chat no client is attached to: the supervisor hands
//! the notice to every connected client (whose terminal posts it) instead of
//! posting it from the daemon, so the banner belongs to the terminal app.

use super::*;

// A chat nobody is attached to goes idle after a prompt a person sent. A
// second client that never attached to it still receives the
// `idle_notification` broadcast. The daemon's own `osascript` post only
// runs when no client is connected, so a green run also posts no real
// desktop notification.
#[test]
fn an_unattached_idle_chat_notifies_every_connected_client() {
    let dir = tempfile::TempDir::new().expect("temp dir");
    let socket = dir.path().join("daemon.sock");
    let agent_dir = dir.path().join("agent");
    std::fs::create_dir_all(&agent_dir).expect("agent dir");
    std::fs::write(agent_dir.join("settings.json"), r#"{"notifyOnIdle":true}"#).expect("settings");
    let cwd = dir.path().join("project");
    std::fs::create_dir_all(&cwd).expect("cwd");
    let script_path = dir.path().join("script.json");
    std::fs::write(
        &script_path,
        serde_json::json!({
            "engine": "faux",
            "responses": [{ "text": "done" }],
        })
        .to_string(),
    )
    .expect("write script");
    let _daemon = spawn_daemon(&socket, &agent_dir);
    let (mut driver, _hello) = Client::connect(&socket);
    let (mut watcher, _hello) = Client::connect(&socket);
    driver.send_command(
        "c1",
        &serde_json::json!({
            "type": "create",
            "config": {
                "cwd": cwd.to_string_lossy(),
                "sessionDir": agent_dir.join("sessions").to_string_lossy(),
                "script": script_path.to_string_lossy(),
            },
        }),
    );
    let created = driver.read_response("c1");
    assert_eq!(created["success"], true, "create failed: {created}");
    let session_id = created["data"]["id"]
        .as_str()
        .or_else(|| created["data"]["sessionId"].as_str())
        .expect("session id in create response")
        .to_string();
    driver.send_command(
        "p1",
        &serde_json::json!({ "type": "prompt", "activeSessionId": session_id, "message": "hi" }),
    );
    let prompt_ack = driver.read_response("p1");
    assert_eq!(prompt_ack["success"], true, "prompt failed: {prompt_ack}");

    let notice =
        watcher.next_line_of_type(&mut std::collections::VecDeque::new(), "idle_notification");
    assert_eq!(
        notice,
        serde_json::json!({
            "type": "idle_notification",
            "title": "Prime Env Harness chat in project",
            "body": "Waiting for your review or reply",
        })
    );
}
