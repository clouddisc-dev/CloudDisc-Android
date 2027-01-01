# Chaquopy 通过 Java 反射访问 Python 对象，不裁剪其运行库。
-keep class com.chaquo.python.** { *; }
-dontwarn com.chaquo.python.**
