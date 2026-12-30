use axum::{
    http::{HeaderMap, HeaderValue},
    response::Json,
};
use utils::response::ApiResponse;

pub(super) async fn health_check() -> (HeaderMap, Json<ApiResponse<String>>) {
    let mut headers = HeaderMap::new();
    if executors::executors::codex::separate_prediction_capacity() {
        headers.insert("x-vk-composer-capacity", HeaderValue::from_static("1"));
    }
    (headers, Json(ApiResponse::success("OK".to_string())))
}
