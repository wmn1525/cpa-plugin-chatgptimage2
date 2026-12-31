package main

import (
	"context"
	"encoding/base64"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/router-for-me/CLIProxyAPI/v7/sdk/pluginapi"
)

// TestParseConfigDefaults 验证插件默认配置与显式配置。
func TestParseConfigDefaults(t *testing.T) {
	cfg, err := parseConfig(nil)
	if err != nil {
		t.Fatalf("parseConfig() error = %v", err)
	}
	if cfg.Model != defaultModel || cfg.BaseURL != defaultBaseURL || cfg.RequestTimeout != 20*time.Minute || !cfg.CleanupConversation || !cfg.FollowCPARouting || cfg.RoutingStrategy != routingStrategyAuto {
		t.Fatalf("默认配置异常: %#v", cfg)
	}
	cfg, err = parseConfig([]byte("model: \" gpt-image-2-web , GPT-IMAGE-2-WEB , web-img \"\nbase_url: http://127.0.0.1:9000/\nrequest_timeout: 30s\ncleanup_conversation: false\nfollow_cpa_routing: false\nrouting_strategy: fill-first\n"))
	if err != nil {
		t.Fatalf("parseConfig(custom) error = %v", err)
	}
	if cfg.Model != "gpt-image-2-web,web-img" || cfg.BaseURL != "http://127.0.0.1:9000" || cfg.RequestTimeout != 30*time.Second || cfg.CleanupConversation || cfg.FollowCPARouting || cfg.RoutingStrategy != routingStrategyFillFirst {
		t.Fatalf("显式配置异常: %#v", cfg)
	}
	if _, err := parseConfig([]byte("routing_strategy: unknown-mode\n")); err == nil {
		t.Fatal("非法 routing_strategy 应返回错误")
	}
}

// TestResolveHostRoutingStrategy 验证 auto 模式读取 CPA routing.strategy 以及显式覆盖优先级。
func TestResolveHostRoutingStrategy(t *testing.T) {
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "config.yaml")
	t.Setenv("CPA_CONFIG_PATH", cfgPath)
	if err := os.WriteFile(cfgPath, []byte("routing:\n  strategy: \"fill-first\"\n"), 0o600); err != nil {
		t.Fatalf("写入临时配置失败: %v", err)
	}
	if got := resolveHostRoutingStrategy("auto"); got != routingStrategyFillFirst {
		t.Fatalf("auto 应读取 fill-first，实际得到 %s", got)
	}
	if err := os.WriteFile(cfgPath, []byte("routing:\n  strategy: \"weighted-round-robin\"\n"), 0o600); err != nil {
		t.Fatalf("更新临时配置失败: %v", err)
	}
	if got := resolveHostRoutingStrategy("auto"); got != routingStrategyWeightedRoundRobin {
		t.Fatalf("auto 应读取 weighted-round-robin，实际得到 %s", got)
	}
	if got := resolveHostRoutingStrategy("round-robin"); got != routingStrategyRoundRobin {
		t.Fatalf("显式策略应覆盖宿主配置，实际得到 %s", got)
	}
	t.Setenv("CPA_CONFIG_PATH", filepath.Join(dir, "missing.yaml"))
	if got := resolveHostRoutingStrategy("auto"); got != routingStrategyRoundRobin {
		t.Fatalf("缺少宿主配置时应回退 round-robin，实际得到 %s", got)
	}
}

// TestParseCredentialWeight 验证数字、字符串、嵌套 metadata 权重与默认回退。
func TestParseCredentialWeight(t *testing.T) {
	cases := []struct {
		name string
		data map[string]any
		want int
	}{
		{"float", map[string]any{"weight": float64(4)}, 4},
		{"string", map[string]any{"weight": "3"}, 3},
		{"metadata", map[string]any{"metadata": map[string]any{"weight": 5}}, 5},
		{"invalid", map[string]any{"weight": 0}, 1},
		{"decimal", map[string]any{"weight": 1.5}, 1},
		{"empty", map[string]any{}, 1},
	}
	for _, tc := range cases {
		if got := parseCredentialWeight(tc.data); got != tc.want {
			t.Fatalf("parseCredentialWeight(%s) = %d, want %d", tc.name, got, tc.want)
		}
	}
}

// TestTokenExpiresBefore 验证已过期、寿命不足和不透明 Token 的筛选语义。
func TestTokenExpiresBefore(t *testing.T) {
	now := time.Now()
	shortToken := testJWT(now.Add(time.Minute).Unix())
	longToken := testJWT(now.Add(time.Hour).Unix())
	if !tokenExpiresBefore(shortToken, now.Add(2*time.Minute)) {
		t.Fatal("寿命不足的 Token 应被跳过")
	}
	if tokenExpiresBefore(longToken, now.Add(2*time.Minute)) {
		t.Fatal("寿命充足的 Token 不应被跳过")
	}
	if tokenExpiresBefore("opaque-token", now.Add(2*time.Minute)) {
		t.Fatal("无法解析 exp 的 Token 应交给上游验证")
	}
}

// testJWT 生成仅供过期时间单元测试使用的无签名 JWT。
func testJWT(expiresAt int64) string {
	payload := fmt.Sprintf(`{"exp":%d}`, expiresAt)
	return "header." + base64.RawURLEncoding.EncodeToString([]byte(payload)) + ".signature"
}

// TestReconfigureKeepsActiveHelper 验证重复配置和普通配置变化不会重启助手。
func TestReconfigureKeepsActiveHelper(t *testing.T) {
	cfg := runtimeConfig{BaseURL: defaultBaseURL, RequestTimeout: time.Minute, HelperPath: "helper-a"}
	plugin := newImagePlugin(cfg)
	original := plugin.helper
	plugin.reconfigure(cfg)
	if plugin.helper != original {
		t.Fatal("相同配置不应替换助手")
	}
	cfg.ProxyURL = "http://127.0.0.1:8080"
	plugin.reconfigure(cfg)
	if plugin.helper != original {
		t.Fatal("助手路径未变化时不应替换助手")
	}
	select {
	case <-original.closed:
		t.Fatal("普通配置变化不应关闭助手")
	default:
	}
}

// TestReconfigureDrainsOldHelper 验证路径热切换等待在途请求释放旧助手。
func TestReconfigureDrainsOldHelper(t *testing.T) {
	cfg := runtimeConfig{BaseURL: defaultBaseURL, RequestTimeout: time.Minute, HelperPath: "helper-a"}
	plugin := newImagePlugin(cfg)
	_, oldClient, release := plugin.acquireHelper()
	oldSlot := plugin.helper
	cfg.HelperPath = "helper-b"
	plugin.reconfigure(cfg)
	if plugin.helper == oldSlot || plugin.helper.client == oldClient {
		t.Fatal("助手路径变化后新请求应切换到新助手")
	}
	select {
	case <-oldSlot.closed:
		t.Fatal("在途请求完成前不应关闭旧助手")
	default:
	}
	release()
	select {
	case <-oldSlot.closed:
	case <-time.After(time.Second):
		t.Fatal("在途请求完成后旧助手未关闭")
	}
}

// TestConcurrentReconfigureLeases 验证高并发租约与多次热切换不会提前关闭助手。
func TestConcurrentReconfigureLeases(t *testing.T) {
	cfg := runtimeConfig{BaseURL: defaultBaseURL, RequestTimeout: time.Minute, HelperPath: "helper-0"}
	plugin := newImagePlugin(cfg)
	const workers = 64
	start := make(chan struct{})
	releases := make(chan func(), workers)
	var wait sync.WaitGroup
	for index := 0; index < workers; index++ {
		wait.Add(1)
		go func() {
			defer wait.Done()
			<-start
			_, _, release := plugin.acquireHelper()
			releases <- release
		}()
	}
	close(start)
	wait.Wait()
	for index := 1; index <= 4; index++ {
		cfg.HelperPath = fmt.Sprintf("helper-%d", index)
		plugin.reconfigure(cfg)
	}
	for index := 0; index < workers; index++ {
		(<-releases)()
	}
	plugin.shutdown()
}

// TestRouteModel 验证仅目标模型和 Images API 路径被劫持。
func TestRouteModel(t *testing.T) {
	plugin := newImagePlugin(runtimeConfig{})
	tests := []struct {
		model   string
		path    string
		handled bool
	}{
		{"gpt-image-2", "/v1/images/generations", true},
		{"GPT-IMAGE-2", "/v1/images/edits", true},
		{"gpt-image-1.5", "/v1/images/generations", false},
		{"gpt-image-2", "/v1/responses", false},
	}
	for _, test := range tests {
		response := plugin.routeModel(pluginapi.ModelRouteRequest{
			RequestedModel: test.model,
			Metadata:       map[string]any{"request_path": test.path},
		})
		if response.Handled != test.handled {
			t.Fatalf("routeModel(%s, %s).Handled = %v", test.model, test.path, response.Handled)
		}
	}
}

// TestRouteModelCustomAlias 验证自定义模型名与逗号分隔别名路由互不劫持。
func TestRouteModelCustomAlias(t *testing.T) {
	defaultPlugin := newImagePlugin(runtimeConfig{})
	if !defaultPlugin.routeModel(pluginapi.ModelRouteRequest{
		RequestedModel: "gpt-image-2",
		Metadata:       map[string]any{"request_path": "/v1/images/edits"},
	}).Handled {
		t.Fatal("默认配置应路由 gpt-image-2")
	}
	if defaultPlugin.routeModel(pluginapi.ModelRouteRequest{
		RequestedModel: "gpt-image-2.6",
		Metadata:       map[string]any{"request_path": "/v1/images/edits"},
	}).Handled {
		t.Fatal("默认配置不应劫持 gpt-image-2.6")
	}

	customPlugin := newImagePlugin(runtimeConfig{Model: "gpt-image-2-web"})
	if !customPlugin.routeModel(pluginapi.ModelRouteRequest{
		RequestedModel: "GPT-IMAGE-2-WEB",
		Metadata:       map[string]any{"request_path": "/v1/images/edits"},
	}).Handled {
		t.Fatal("自定义模型名应忽略大小写匹配")
	}
	if customPlugin.routeModel(pluginapi.ModelRouteRequest{
		RequestedModel: "gpt-image-2",
		Metadata:       map[string]any{"request_path": "/v1/images/edits"},
	}).Handled {
		t.Fatal("自定义模型名生效后不应再劫持默认 gpt-image-2")
	}

	multiPlugin := newImagePlugin(runtimeConfig{Model: "gpt-image-2-web, web-img"})
	for _, model := range []string{"gpt-image-2-web", "WEB-IMG"} {
		if !multiPlugin.routeModel(pluginapi.ModelRouteRequest{
			RequestedModel: model,
			Metadata:       map[string]any{"request_path": "/v1/images/generations"},
		}).Handled {
			t.Fatalf("逗号分隔别名应匹配 %s", model)
		}
	}
	if multiPlugin.routeModel(pluginapi.ModelRouteRequest{
		RequestedModel: "gpt-image-2.6-sunburst",
		Metadata:       map[string]any{"request_path": "/v1/images/generations"},
	}).Handled {
		t.Fatal("逗号分隔别名不应劫持未配置模型")
	}
}

// TestRegistration 验证插件注册能力与格式声明。
func TestRegistration(t *testing.T) {
	registration := registrationInfo()
	expectedVersion := os.Getenv("CPAIMAGE_EXPECT_VERSION")
	if expectedVersion == "" {
		expectedVersion = "dev"
	}
	if registration.Metadata.Version != expectedVersion || registration.Metadata.Author != "wmn1525" {
		t.Fatalf("开发构建元数据异常: %#v", registration.Metadata)
	}
	if registration.Metadata.GitHubRepository != pluginRepositoryURL {
		t.Fatalf("GitHubRepository = %q, want %q", registration.Metadata.GitHubRepository, pluginRepositoryURL)
	}
	if !registration.Capabilities.ModelProvider || !registration.Capabilities.ModelRouter || !registration.Capabilities.Executor {
		t.Fatal("缺少模型提供、路由或执行器能力")
	}
	if registration.Capabilities.ExecutorModelScope != pluginapi.ExecutorModelScopeStatic {
		t.Fatalf("ExecutorModelScope = %s", registration.Capabilities.ExecutorModelScope)
	}
	if len(registration.Capabilities.ExecutorInputFormats) != 1 || registration.Capabilities.ExecutorInputFormats[0] != "openai-image" {
		t.Fatalf("输入格式异常: %#v", registration.Capabilities.ExecutorInputFormats)
	}
}

// TestStaticModels 验证默认与自定义模型名均以 openai-image 类型注册到 CPA。
func TestStaticModels(t *testing.T) {
	defaultResp := newImagePlugin(runtimeConfig{}).staticModels()
	if defaultResp.Provider != pluginID || len(defaultResp.Models) != 1 || defaultResp.Models[0].ID != defaultModel {
		t.Fatalf("默认模型注册异常: %#v", defaultResp)
	}
	if defaultResp.Models[0].Type != "openai-image" || defaultResp.Models[0].Object != "model" || defaultResp.Models[0].OwnedBy != "openai" {
		t.Fatalf("默认模型元数据异常: %#v", defaultResp.Models[0])
	}
	customResp := newImagePlugin(runtimeConfig{Model: "gpt-image-2-web, web-img"}).staticModels()
	if len(customResp.Models) != 2 || customResp.Models[0].ID != "gpt-image-2-web" || customResp.Models[1].ID != "web-img" {
		t.Fatalf("自定义模型注册异常: %#v", customResp)
	}
	for _, model := range customResp.Models {
		if model.Type != "openai-image" || len(model.SupportedGenerationMethods) != 1 || model.SupportedGenerationMethods[0] != "images" {
			t.Fatalf("自定义模型元数据异常: %#v", model)
		}
	}
}

// TestMetadataString 验证执行元数据字符串读取。
func TestMetadataString(t *testing.T) {
	if value := metadataString(map[string]any{"request_path": "/v1/images/generations"}, "request_path"); value != "/v1/images/generations" {
		t.Fatalf("metadataString() = %q", value)
	}
}

// TestHasRefreshedCredential 验证只有新 Token 才触发第二次完整生成。
func TestHasRefreshedCredential(t *testing.T) {
	previous := []helperCredential{{AccessToken: "old-a"}, {AccessToken: "old-b"}}
	if hasRefreshedCredential(previous, []helperCredential{{AccessToken: "old-b"}}) {
		t.Fatal("仅删除旧凭证不应被视为 Token 刷新")
	}
	if !hasRefreshedCredential(previous, []helperCredential{{AccessToken: "new-a"}}) {
		t.Fatal("新 Token 应被识别为已刷新凭证")
	}
}

// TestRemainingTimeoutSeconds 验证助手重试只获得原请求剩余时间。
func TestRemainingTimeoutSeconds(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 1500*time.Millisecond)
	defer cancel()
	seconds := remainingTimeoutSeconds(ctx)
	if seconds < 1 || seconds > 2 {
		t.Fatalf("remainingTimeoutSeconds() = %d, want 1..2", seconds)
	}
}
