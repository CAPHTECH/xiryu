import org.junit.jupiter.api.DynamicTest
import org.junit.jupiter.api.TestFactory
import java.nio.file.Path
import xiryu.Plan
import xiryu.NotRun
import org.opentest4j.TestAbortedException

class PaymentTest {
    @TestFactory
    fun payment(): List<DynamicTest> {
        val java = Path.of(System.getProperty("java.home"), "bin", "java")
        val config = Path.of(System.getenv("XIRYU_SUITE") ?: "../contracts/payment.json")
        val plan = Plan(Path.of("../bridge.py"), config,
            listOf(java.toString(), "-cp", System.getProperty("driver.classpath"), "PaymentDriverKt"))
        return plan.ids.map { id ->
            DynamicTest.dynamicTest(id) {
                try {
                    plan.checkCase(id)
                } catch (e: NotRun) {
                    throw TestAbortedException(e.message)
                }
            }
        }
    }
}
