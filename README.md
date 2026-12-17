# Media Hub

PT RSS 海报墙订阅、TMDB 识别重命名（`-[tmdb=编号]`）、Emby 缺集核对、qBittorrent 多端管理与 CloudDrive2 网盘清理工具。

## Docker 部署

```yaml
services:
  media-hub:
    image: bbplin/media-hub:latest
    container_name: media-hub
    restart: unless-stopped
    network_mode: host
    environment:
      - TZ=Asia/Shanghai
      - PORT=18088
      - DATA_DIR=/data
      - LOG_LEVEL=INFO
      # 如需在非可信局域网或反向代理公网暴露，建议设置访问密码
      # - AUTH_PASSWORD=your_password
    volumes:
      - ./data:/data
      - /path/to/downloads:/downloads
```

启动：

```bash
docker compose up -d
```

访问 `http://<server-ip>:18088`。

## 首次配置顺序

1. **媒体库管理 → 连接与代理**：配置 TMDB API Key（可选全局代理、Emby 地址与 Key）。
2. **RSS 订阅源**：添加 PT 站点订阅链接（刷新间隔最小 300 秒）。
3. **下载器管理**：添加 qBittorrent 客户端，并配置「追更下载路径与分类」、分类规则或季集偏移规则。
4. **运行模式**：默认开启四路**观察模式（dry-run）**推演不实际改文件或下载，确认预览无误后再开启对应开关切换自动运行。

## 安全与备份说明

- **访问鉴权**：默认免登录以便本地/可信内网开箱即用；若暴露至不可信局域网或公网，请务必配置环境变量 `AUTH_PASSWORD` 或通过反向代理加鉴权。
- **数据备份**：核心配置、订阅与重命名记录全部保存在 `./data/media_hub.db`（内含客户端密码与 API Key，请妥善保管备份文件）；可在「媒体库管理 → 连接与代理」中一键下载数据库快照。
- **版本升级**：`docker compose pull && docker compose up -d`。
