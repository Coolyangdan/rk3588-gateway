# ============================================================
# EAP-TLS 客户端(网关用"客户端证书"做 EAP 认证) —— 模板, 由 install-ipsec.sh 渲染
#
# 和 AUTH=cert 的区别:
#   cert     : IKE 阶段就用证书互相校验(站点到站点)
#   eap-tls  : IKE 阶段先走 EAP, 证书校验发生在 EAP-TLS 握手内部;
#              常见于"网关主动连企业 VPN 网关/云侧 EAP 服务端"的场景
#
# 前置条件:
#   1) eap-tls 插件           libstrongswan-eap-tls.so(发行版自带)
#   2) 客户端证书 + 私钥 + CA  sudo bash gen-certs.sh 生成
#   3) 服务端证书要能被 CA_CERT 校验, 且对端身份 = @REMOTE_ID@
# ============================================================
connections {
    gateway-eap-tls {
        version = 2
        local_addrs  = %any
        remote_addrs = @REMOTE_GW@
        proposals = aes256-sha256-modp1024, aes256-sha1-modp1024, aes256-sha256-ecp256, aes256-sha256-modp2048, aes256-sha1-modp2048
        rekey_time = 3600
        dpd_delay = 30
        mobike = yes

        local {
            auth   = eap-tls
            certs  = @LOCAL_CERT@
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
