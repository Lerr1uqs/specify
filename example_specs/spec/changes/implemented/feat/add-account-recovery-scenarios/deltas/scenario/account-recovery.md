# delta

## [ADDED] [verified-password-reset] 身份验证通过后重置密码

### 触发条件

用户忘记密码，通过已绑定的恢复方式发起恢复，并在凭证有效期内完成身份验证。见 @[capability:account-recovery:request-recovery] 和 @[rule:recovery-policy:challenge-expiry]。

### 支持范围与处理结果

**支持。** 用户可以设置新密码，重置成功后可以用新密码登录。见 @[capability:account-recovery:reset-password]。

## [ADDED] [notification-password-reset] 通知服务在投递过程中重置密码

### 触发条件

通知服务收到认证服务提交的恢复通知投递请求。

### 支持范围与处理结果

**明确排除。** 投递请求只委托通知投递。通知送达或返回投递回执都不会触发密码重置。密码更新由认证服务负责。见 @[component:notification-service:delivery] 和 @[architecture:identity-platform:data-flow]。

## [ADDED] [expired-challenge-rejected] 提交过期恢复凭证

### 触发条件

用户在密码重置入口提交已超过有效期的恢复凭证。见 @[rule:recovery-policy:challenge-expiry]。

### 支持范围与处理结果

**尽早拒绝。** 认证服务在入口校验凭证有效期，并在写入新密码之前拒绝请求。用户看到重置失败，原密码仍可登录。见 @[architecture:identity-platform:data-flow] 和 @[test:account-recovery-acceptance:expired-challenge-rejected]。
