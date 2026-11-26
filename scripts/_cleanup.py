import sqlite3

p = r"D:\doubaofolder\chats\2026-11-26\new-chat-2\nexus\data\nexus.db"
c = sqlite3.connect(p)
c.execute("DELETE FROM messages WHERE content = ?", ("@林岚 111",))
c.execute("UPDATE tasks SET status='CANCELLED' WHERE status='RUNNING'")
c.commit()
print("cleaned", c.total_changes)
