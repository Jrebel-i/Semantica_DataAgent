# 支付成功率

## 排除规则

排除内部测试订单。

不计入已经撤销的支付。

```sql
WHERE is_test = FALSE
  AND payment_status <> 'cancelled'
```
