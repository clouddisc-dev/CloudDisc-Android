package com.clouddisc.android;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.util.Log;

/** 仅在用户未主动停止服务时，开机后恢复前台内核。 */
public final class BootReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {
        if (intent == null || !Intent.ACTION_BOOT_COMPLETED.equals(intent.getAction())) return;
        if (CloudDiscService.isUserStopped(context)) return;
        try { CloudDiscService.start(context); }
        catch (Throwable error) { Log.e("CloudDiscBoot", "开机恢复失败", error); }
    }
}
