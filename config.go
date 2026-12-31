package main

import (
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"gopkg.in/yaml.v3"
)

const (
	defaultBaseURL                    = "https://chatgpt.com"
	defaultModel                      = "gpt-image-2"
	routingStrategyAuto               = "auto"
	routingStrategyRoundRobin         = "round-robin"
	routingStrategyWeightedRoundRobin = "weighted-round-robin"
	routingStrategyFillFirst          = "fill-first"
)

type pluginConfig struct {
	Model               string `yaml:"model"`
	BaseURL             string `yaml:"base_url"`
	RequestTimeout      string `yaml:"request_timeout"`
	ProxyURL            string `yaml:"proxy_url"`
	CFCookies           string `yaml:"cf_cookies"`
	CleanupConversation *bool  `yaml:"cleanup_conversation"`
	FollowCPARouting    *bool  `yaml:"follow_cpa_routing"`
	RoutingStrategy     string `yaml:"routing_strategy"`
	HelperPath          string `yaml:"helper_path"`
}

type runtimeConfig struct {
	Model               string
	BaseURL             string
	RequestTimeout      time.Duration
	ProxyURL            string
	CFCookies           string
	CleanupConversation bool
	FollowCPARouting    bool
	RoutingStrategy     string
	HelperPath          string
}

// normalizeModels 规范化逗号分隔的模型名列表，去重并保留首次出现的写法。
func normalizeModels(raw string) string {
	seen := make(map[string]struct{})
	models := make([]string, 0)
	for _, part := range strings.Split(raw, ",") {
		name := strings.TrimSpace(part)
		if name == "" {
			continue
		}
		key := strings.ToLower(name)
		if _, exists := seen[key]; exists {
			continue
		}
		seen[key] = struct{}{}
		models = append(models, name)
	}
	if len(models) == 0 {
		return defaultModel
	}
	return strings.Join(models, ",")
}

// modelNames 返回配置中规范化后的模型名列表，默认包含 gpt-image-2。
func (c runtimeConfig) modelNames() []string {
	return strings.Split(normalizeModels(c.Model), ",")
}

// matchesModel 判断请求模型名是否命中配置中的任意别名。
func (c runtimeConfig) matchesModel(requested string) bool {
	target := strings.ToLower(strings.TrimSpace(requested))
	if target == "" {
		return false
	}
	for _, name := range c.modelNames() {
		if strings.ToLower(name) == target {
			return true
		}
	}
	return false
}

// parseRoutingStrategy 校验并规范化同层路由策略配置。
func parseRoutingStrategy(raw string) (string, error) {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "", routingStrategyAuto:
		return routingStrategyAuto, nil
	case routingStrategyRoundRobin:
		return routingStrategyRoundRobin, nil
	case routingStrategyWeightedRoundRobin:
		return routingStrategyWeightedRoundRobin, nil
	case routingStrategyFillFirst:
		return routingStrategyFillFirst, nil
	default:
		return "", fmt.Errorf("routing_strategy 仅支持 auto、round-robin、weighted-round-robin 或 fill-first")
	}
}

// resolveHostRoutingStrategy 解析生效的同层路由策略；auto 时尝试读取 CPA 配置文件中的 routing.strategy。
func resolveHostRoutingStrategy(configured string) string {
	normalized, err := parseRoutingStrategy(configured)
	if err == nil && normalized != routingStrategyAuto {
		return normalized
	}
	configPath := strings.TrimSpace(os.Getenv("CPA_CONFIG_PATH"))
	if configPath == "" {
		configPath = "config.yaml"
	}
	raw, errRead := os.ReadFile(configPath)
	if errRead != nil {
		return routingStrategyRoundRobin
	}
	var host struct {
		Routing struct {
			Strategy string `yaml:"strategy"`
		} `yaml:"routing"`
	}
	if errYAML := yaml.Unmarshal(raw, &host); errYAML != nil {
		return routingStrategyRoundRobin
	}
	strategy, errStrategy := parseRoutingStrategy(host.Routing.Strategy)
	if errStrategy != nil || strategy == routingStrategyAuto {
		return routingStrategyRoundRobin
	}
	return strategy
}

// parseConfig 解析并校验插件 YAML 配置。
func parseConfig(raw []byte) (runtimeConfig, error) {
	cfg := pluginConfig{}
	if len(raw) > 0 {
		if err := yaml.Unmarshal(raw, &cfg); err != nil {
			return runtimeConfig{}, fmt.Errorf("解析插件配置失败: %w", err)
		}
	}
	baseURL := strings.TrimRight(strings.TrimSpace(cfg.BaseURL), "/")
	if baseURL == "" {
		baseURL = defaultBaseURL
	}
	timeout := 20 * time.Minute
	if value := strings.TrimSpace(cfg.RequestTimeout); value != "" {
		parsed, err := time.ParseDuration(value)
		if err != nil || parsed <= 0 {
			return runtimeConfig{}, fmt.Errorf("request_timeout 必须是正数 Go duration")
		}
		timeout = parsed
	}
	cleanup := true
	if cfg.CleanupConversation != nil {
		cleanup = *cfg.CleanupConversation
	}
	followCPARouting := true
	if cfg.FollowCPARouting != nil {
		followCPARouting = *cfg.FollowCPARouting
	}
	routingStrategy, errStrategy := parseRoutingStrategy(cfg.RoutingStrategy)
	if errStrategy != nil {
		return runtimeConfig{}, errStrategy
	}
	helperPath, errHelper := resolveHelperPath(strings.TrimSpace(cfg.HelperPath))
	if errHelper != nil {
		return runtimeConfig{}, errHelper
	}
	return runtimeConfig{
		Model:               normalizeModels(cfg.Model),
		BaseURL:             baseURL,
		RequestTimeout:      timeout,
		ProxyURL:            strings.TrimSpace(cfg.ProxyURL),
		CFCookies:           strings.TrimSpace(cfg.CFCookies),
		CleanupConversation: cleanup,
		FollowCPARouting:    followCPARouting,
		RoutingStrategy:     routingStrategy,
		HelperPath:          helperPath,
	}, nil
}

// resolveHelperPath 解析助手路径并兼容 CPA 的 DLL 临时影子加载目录。
func resolveHelperPath(configured string) (string, error) {
	if configured != "" {
		if filepath.IsAbs(configured) {
			return filepath.Clean(configured), nil
		}
		if absolute, err := filepath.Abs(configured); err == nil {
			return absolute, nil
		}
	}
	helperName := helperExecutableName()
	candidates := []string{
		helperExecutablePath(),
		filepath.Join("plugins", runtime.GOOS, runtime.GOARCH, helperName),
		filepath.Join("plugins", helperName),
		helperName,
	}
	for _, candidate := range candidates {
		if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
			if absolute, errAbs := filepath.Abs(candidate); errAbs == nil {
				return absolute, nil
			}
		}
	}
	embeddedPath, errEmbedded := embeddedHelperPath()
	if errEmbedded != nil {
		return "", errEmbedded
	}
	if embeddedPath != "" {
		return embeddedPath, nil
	}
	return candidates[0], nil
}
