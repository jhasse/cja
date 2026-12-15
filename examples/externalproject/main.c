#include <cjson/cJSON.h>
#include <stdio.h>

int main(void) {
    cJSON *json = cJSON_Parse("{\"hello\": \"world\"}");
    printf("hello %s\n", cJSON_GetObjectItem(json, "hello")->valuestring);
    cJSON_Delete(json);
    return 0;
}
