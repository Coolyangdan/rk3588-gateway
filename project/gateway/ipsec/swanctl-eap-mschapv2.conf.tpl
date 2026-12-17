# ============================================================
# EAP-MSCHAPv2 客户端(用户名+密码) —— 模板, 由 install-ipsec.sh 渲染
#
# 用途: 对端只支持"账号密码"认证时(很多企业 VPN 网关/云侧接入都这样)。
# 特点: 部署最轻(不需要证书、不需要 SIM), 但密码强度就是全部安全性。
#
# 前置条件:
#   1) eap-mschapv2 插件      libstrongswan-eap-mschapv2.so
#      —— 发行版不打包, 用 sudo bash build-aka-provider.sh 一起编
#   2) 用户名/密码写入 secrets(脚本会写, 权限 600)
#   3) 服务端证书仍要校验(remote.auth=pubkey), 所以还要 CA
# ============================================================
connections {
    gateway-eap-mschapv2 {
        version = 2
        local_addrs  = %any
        remote_addrs = @REMOTE_GW@
        proposals = aes256-sha256-modp1024, aes256-sha1-modp1024, aes256-sha256-ecp256, aes256-sha256-modp2048, aes256-sha1-modp2048
        rekey_time = 3600
        dpd_delay = 30
        mobike = yes

        local {
            auth   = eap-mschapv2
            eap_id = @EAP_ID@
        }
        remote {
            auth    = pubkey
            cacerts = @CA_CERT@
            id      = @REMOTE_ID@
        }

        children {
            net-net {
                local_ts  = @LOCAL_NET@
                remote_ts = @REMOTE_NET@
                esp_proposals = aes256-sha256, aes256-sha1, aes128-sha256, 3des-sha1, aes256-sha256-modp1024, aes256-sha1-modp1024, aes128-sha256-modp1024, aes256gcm16-ecp256, aes256-sha256-modp2048, aes128-sha256-modp2048
                start_action = trap
                close_action = trap
                dpd_action   = restart
                life_time    = 3600
                rekey_time   = 0
            }
        }
    }
}
