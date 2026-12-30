# 成都自来水 Home Assistant 集成

非官方集成。改写自 [sunrise0-li/ha-cdwater](https://github.com/sunrise0-li/ha-cdwater)（MIT）。
原版用的旧网上营业厅已下线，本版改用新营业厅 weixin.cdwater.com.cn，用微信扫码登录，不再需要 OCR 容器。

## 安装

1. 集市（HACS）里添加自定义仓库：https://github.com/imichaelwong/ha-cdwater，类别 Integration，然后下载。
2. 重启 Home Assistant。
3. 设置 -> 设备与服务 -> 添加集成 -> Chengdu Water，填 9 位用户号。
4. 在该集成上点“重新认证”或“重新配置”，用微信扫码。
   扫码的微信要先在营业厅绑定过这个户号。

登录过期后会提示重新扫码。
